"""DeepSeek 网页账号的登录 / 校验 / 自动续期。

- 账密换 userToken 走 iOS 客户端登录接口（网页登录被 AWS WAF 拦）；
- 用户用「邮箱 + 密码」绑定时，会把邮箱 + 加密后的密码存进渠道 config（``login_email`` / ``login_password``），
  这样 userToken 过期（DeepSeek 侧几小时到几天就会登出）时可以自动重新登录换新 token，用户不用手动重扫；
- 加密密钥来自环境变量 ``REVGATE_SECRET_KEY``，没有就放在数据目录的 ``.secret_key``（首次自动生成，0600）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import time
from pathlib import Path

import httpx
from sqlalchemy import select

from revgate_core import Channel, Database, secretbox
from revgate_core.models import utcnow

from . import deepseek_browser

log = logging.getLogger("revgate.deepseek_auth")

_IOS_UAS = [
    "DeepSeek/2 CFNetwork/1568.100.1 Darwin/24.0.0",
    "DeepSeek/2.1 CFNetwork/1568.100.1 Darwin/24.0.0",
    "DeepSeek/2 CFNetwork/1490.0.4 Darwin/23.4.0",
    "DeepSeek/2.0 CFNetwork/1568.100.1 Darwin/24.1.0",
]
_IOS_VERSIONS = ["2.0.4", "2.0.2", "2.1.0", "2.0.1", "1.10.1"]

LOGIN_URL = "https://chat.deepseek.com/api/v0/users/login"
SESSION_CREATE_URL = "https://chat.deepseek.com/api/v0/chat_session/create"


class DeepSeekLoginError(Exception):
    """登录 DeepSeek 失败；``status`` 给 HTTP 层用（400 账号问题 / 502 上游问题）。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _ios_headers() -> dict[str, str]:
    return {
        "accept": "application/json",
        "content-type": "application/json",
        "user-agent": random.choice(_IOS_UAS),
        "x-client-bundle-id": "com.deepseek.chat",
        "x-client-locale": "zh_CN",
        "x-client-platform": "ios",
        "x-client-timezone-offset": random.choice(["28800", "3600", "0", "7200", "32400"]),
        "x-client-version": random.choice(_IOS_VERSIONS),
        "x-rangers-id": str(random.randint(10**18, 10**19 - 1)),
    }


def parse_account(account: str) -> tuple[str, str]:
    """把「手机号或邮箱」拆成 iOS 登录接口要的 (email, mobile) 字段。

    - 含 ``@`` 视为邮箱；
    - 其余视为中国大陆手机号（允许 ``+86`` / ``86`` / 空格 / 短横线写法）。
    """
    acc = (account or "").strip()
    if "@" in acc:
        return acc.lower(), ""
    digits = "".join(ch for ch in acc if ch.isdigit())
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return "", digits


async def deepseek_password_login(account: str, password: str) -> str:
    """用 DeepSeek 账号的「手机号或邮箱 + 密码」换 userToken（走 iOS 客户端登录接口，绕开网页 WAF）。

    注意：如果账号平时只用短信验证码 / 微信扫码登录、从没设过密码，需要先在 chat.deepseek.com
    登录页 →「密码登录」→「忘记密码」用验证码设一个密码，才能走这条路。
    """
    email, mobile = parse_account(account)
    payload = {
        "email": email,
        "mobile": mobile,
        "area_code": "+86" if mobile else "",
        "password": password,
        "device_id": base64.b64encode(os.urandom(32)).decode(),
        "os": "ios",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(LOGIN_URL, json=payload, headers=_ios_headers())
    except Exception as e:  # noqa: BLE001
        raise DeepSeekLoginError(f"连接 DeepSeek 登录接口失败: {e}", 502) from e
    if r.status_code == 202 and r.headers.get("x-amzn-waf-action"):
        raise DeepSeekLoginError("DeepSeek 登录被 AWS WAF 拦截，请改用「粘贴 userToken」方式绑定", 502)
    try:
        data = r.json()
    except Exception as e:  # noqa: BLE001
        raise DeepSeekLoginError(f"DeepSeek 登录返回非 JSON（HTTP {r.status_code}）", 502) from e
    block = data.get("data") or {}
    biz = block.get("biz_data") or {}
    token = ((biz.get("user") or {}).get("token")) or ""
    if r.status_code != 200 or data.get("code", 0) != 0 or block.get("biz_code", 0) != 0 or not token:
        msg = block.get("biz_msg") or data.get("msg") or f"HTTP {r.status_code}"
        if "PASSWORD_OR_USER_NAME_IS_WRONG" in str(msg) or "密码错误" in str(block.get("biz_toast") or ""):
            raise DeepSeekLoginError(
                "账号或密码不对。如果你平时是短信验证码 / 微信扫码登录、还没设过密码："
                "请到 chat.deepseek.com 登录页 →「密码登录」→「忘记密码」用验证码设一个密码后，再用「手机号 + 该密码」绑定",
                400,
            )
        raise DeepSeekLoginError(f"DeepSeek 登录失败: {msg}", 400)
    return token


async def deepseek_validate_token(token: str) -> str | None:
    """用 create_session 轻量校验 token 是否有效；返回错误文本（None=有效/无法确认）。"""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-client-platform": "web",
        "x-client-version": "2.2.0",
        "x-client-locale": "zh_CN",
        "x-client-bundle-id": "com.deepseek.chat",
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(SESSION_CREATE_URL, json={}, headers=headers)
        data = r.json()
    except Exception:  # noqa: BLE001 —— 校验接口异常不阻塞绑定
        return None
    code = data.get("code", 0)
    if code == 40003:
        return "userToken 无效或已失效（INVALID_TOKEN），请重新登录获取"
    return None


# ---------------------------------------------------------------------------
# 凭据加密：密钥来源
# ---------------------------------------------------------------------------

def _sqlite_path(cfg) -> Path:
    url = str(getattr(cfg.database, "url", "") or "")
    if ":///" in url:
        return Path(url.split(":///", 1)[1])
    return Path("data/revgate.db")


def load_secret_key(cfg) -> bytes:
    """取加密密钥：优先环境变量 REVGATE_SECRET_KEY，否则数据目录下的 .secret_key（首次生成）。"""
    env = (os.environ.get("REVGATE_SECRET_KEY") or "").strip()
    if env:
        return secretbox.derive_key(env)
    data_dir = _sqlite_path(cfg).parent
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        pass
    key_file = data_dir / ".secret_key"
    try:
        raw = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        raw = ""
    if not raw:
        raw = os.urandom(32).hex()
        try:
            key_file.write_text(raw, encoding="utf-8")
            os.chmod(key_file, 0o600)
        except OSError as e:  # noqa: BLE001
            log.warning("写入 .secret_key 失败（重启后已存凭据将无法解密）: %s", e)
    return secretbox.derive_key(raw)


def encrypt_password(password: str, key: bytes) -> str:
    return secretbox.encrypt_text(password, key)


# ---------------------------------------------------------------------------
# 浏览器会话存档（cookies + localStorage）：密码登录成功后存一份，续期时带上
# ---------------------------------------------------------------------------

def state_dir(cfg) -> Path:
    d = _sqlite_path(cfg).parent / "ds_states"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path(cfg, channel_id: int) -> Path:
    return state_dir(cfg) / f"channel_{channel_id}.json"


def save_state_file(cfg, channel_id: int, state: dict) -> None:
    if not state:
        return
    try:
        p = state_path(cfg, channel_id)
        p.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.chmod(p, 0o600)
    except OSError as e:  # noqa: BLE001
        log.warning("保存 DeepSeek 浏览器会话失败 channel=%s: %s", channel_id, e)


def load_state_file(cfg, channel_id: int) -> dict | None:
    if cfg is None:
        return None
    try:
        return json.loads(state_path(cfg, channel_id).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def decrypt_password(blob: str, key: bytes) -> str | None:
    return secretbox.decrypt_text(blob, key)


# ---------------------------------------------------------------------------
# 自动续期：userToken 过期时用保存的账密重新登录换新 token
# ---------------------------------------------------------------------------

class DeepSeekTokenRefresher:
    """给「保存了账密的 deepseek-web 渠道」自动续期 userToken。

    - 按渠道加锁，避免并发请求同时触发多次登录（互相把对方踢掉）；
    - 同一渠道 60 秒内刚成功续期过就跳过（防请求风暴重复登录）；
    - 返回 (ok, message)：no_credentials / 登录失败原因 都放进 message 里。
    """

    def __init__(self, db: Database, key: bytes, *, config=None, min_interval: float = 60.0):
        self.db = db
        self.key = key
        self.config = config
        self.min_interval = min_interval
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_ok: dict[int, float] = {}

    def _lock(self, channel_id: int) -> asyncio.Lock:
        lk = self._locks.get(channel_id)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[channel_id] = lk
        return lk

    async def has_credentials(self, channel_id: int) -> bool:
        async with self.db.session() as s:
            ch = await s.get(Channel, channel_id)
            if ch is None:
                return False
            try:
                cfg = json.loads(ch.config or "{}")
            except ValueError:
                return False
        return bool((cfg.get("login_account") or cfg.get("login_email")) and cfg.get("login_password"))

    async def refresh(self, channel_id: int) -> tuple[bool, str]:
        lock = self._lock(channel_id)
        async with lock:
            now = time.monotonic()
            if channel_id in self._last_ok and now - self._last_ok[channel_id] < self.min_interval:
                return True, "recently_refreshed"
            async with self.db.session() as s:
                ch = await s.get(Channel, channel_id)
                if ch is None:
                    return False, "channel not found"
                try:
                    cfg = json.loads(ch.config or "{}")
                except ValueError:
                    cfg = {}
            account = str(cfg.get("login_account") or cfg.get("login_email") or "").strip()
            enc = str(cfg.get("login_password") or "")
            if not account or not enc:
                return False, "no_credentials"
            password = decrypt_password(enc, self.key)
            if not password:
                await self._record_error(channel_id, "保存的 DeepSeek 密码无法解密（加密密钥可能变了），请重新绑定邮箱密码")
                return False, "decrypt_failed"
            old_token = str(cfg.get("user_token") or "")
            state = load_state_file(self.config, channel_id)

            # 1) 带保存的浏览器会话重新打开站点：同设备可能直接给出新 token
            if state:
                try:
                    tok, why = await deepseek_browser.refresh_with_state(state, old_token)
                except Exception as e:  # noqa: BLE001
                    tok, why = None, str(e)
                if tok:
                    await self._save_token(channel_id, tok)
                    self._last_ok[channel_id] = time.monotonic()
                    log.info("deepseek 自动续期成功（浏览器会话） channel=%s", channel_id)
                    return True, "refreshed"

            # 2) 用保存的账密在「干净」浏览器上下文里重新登录（不能带存档：已登录状态打开 /sign_in 会直接跳首页，找不到密码登录表单；
            #    有时会要短信验证 → 需要用户回来点一次）
            try:
                res = await deepseek_browser.login_with_password(None, account, password)
            except Exception as e:  # noqa: BLE001
                res = {"status": "error", "message": f"浏览器登录异常: {e}"}
            if res.get("status") == "ok" and res.get("token"):
                await self._save_token(channel_id, res["token"])
                if res.get("state"):
                    save_state_file(self.config, channel_id, res["state"])
                self._last_ok[channel_id] = time.monotonic()
                log.info("deepseek 自动续期成功（浏览器密码登录） channel=%s", channel_id)
                return True, "refreshed"
            if res.get("status") == "mfa":
                await self._record_error(channel_id, "自动续期需要短信验证码：请到控制台「我的 DeepSeek」重新登录一次")
                return False, "mfa_required"

            # 3) 兜底：iOS 登录接口（随机 device_id 可能被风控 RISK_DEVICE_DETECTED）
            try:
                token = await deepseek_password_login(account, password)
            except DeepSeekLoginError as e:
                msg = str(e)
                bmsg = str(res.get("message") or "")
                detail = f"{msg}（浏览器登录：{bmsg}）" if bmsg else msg
                log.warning("deepseek 自动续期失败 channel=%s: %s", channel_id, detail)
                await self._record_error(channel_id, f"自动续期失败：{detail}")
                return False, detail
            if not token:
                return False, "empty_token"
            await self._save_token(channel_id, token)
            self._last_ok[channel_id] = time.monotonic()
            log.info("deepseek 自动续期成功 channel=%s account=%s", channel_id, account)
            return True, "refreshed"

    async def _save_token(self, channel_id: int, token: str) -> None:
        async with self.db.session() as s:
            ch = await s.get(Channel, channel_id)
            if ch is None:
                return
            try:
                cur = json.loads(ch.config or "{}")
            except ValueError:
                cur = {}
            cur["user_token"] = token
            ch.config = json.dumps(cur, ensure_ascii=False)
            ch.healthy = True
            ch.fail_count = 0
            ch.last_error = None
            ch.last_test_at = utcnow()
            await s.commit()

    async def _record_error(self, channel_id: int, message: str) -> None:
        async with self.db.session() as s:
            ch = await s.get(Channel, channel_id)
            if ch is None:
                return
            ch.last_error = message[:2000]
            await s.commit()


async def refresh_channel_by_id(db: Database, key: bytes, channel_id: int) -> tuple[bool, str]:
    """一次性续期（测试/脚本用）。"""
    return await DeepSeekTokenRefresher(db, key, min_interval=0).refresh(channel_id)
