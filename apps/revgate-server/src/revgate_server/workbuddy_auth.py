"""腾讯 WorkBuddy 登录 / 校验 / 令牌续期。

和 DeepSeek 那套同思路，做成控制台自助：
1. 用户点「浏览器授权登录」→ 服务端调 ``POST /v2/plugin/auth/state?platform=workbuddy``
   拿到 state 与 authUrl → 控制台展示链接/跳转，用户在浏览器完成登录；
2. 控制台轮询 ``GET /v2/plugin/auth/token?state=...``，拿到 accessToken + refreshToken，
   再查 ``/v2/plugin/login/account`` 得到账号昵称/uid/enterpriseId；
3. 写入该用户的 ``workbuddy`` 渠道并拉 ``/v3/config`` 更新可用模型列表；
4. accessToken 失效（401 invalid_token）时，服务层/看门狗回调 ``WorkBuddyTokenRefresher``
   用 refreshToken 走 ``POST /v2/plugin/auth/token/refresh`` 自动换新，无需用户再操作。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx
from sqlalchemy import select

from revgate_core import Channel, Database
from revgate_core.models import utcnow

log = logging.getLogger("revgate.workbuddy")

DEFAULT_ENDPOINT = "https://www.workbuddy.cn"
CLIENT_APP_VERSION = "5.9.3"
CLIENT_CLI_VERSION = "2.165.0"
DEFAULT_DOMAIN = "www.workbuddy.cn"
PENDING_CODE = 11217


def _user_agent() -> str:
    return f"WorkBuddy/{CLIENT_APP_VERSION} WorkBuddy/{CLIENT_APP_VERSION} CLI/{CLIENT_CLI_VERSION}"


def _no_auth_headers() -> dict[str, str]:
    """未登录阶段（取授权 state / 轮询 token）用的头。"""
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _user_agent(),
        "X-Domain": DEFAULT_DOMAIN,
        "X-No-Authorization": "true",
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
    }


def _api_headers(cfg: dict[str, Any], *, accept: str = "application/json") -> dict[str, str]:
    """已登录阶段（查账号 / 拉模型 / 校验 API Key）用的头。"""
    domain = str(cfg.get("domain") or DEFAULT_DOMAIN)
    token = str(cfg.get("access_token") or cfg.get("api_key") or "").strip()
    headers = {
        "Content-Type": "application/json",
        "Accept": accept,
        "User-Agent": _user_agent(),
        "X-Domain": domain,
        "X-Product": "SaaS",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": CLIENT_APP_VERSION,
        "X-Requested-With": "XMLHttpRequest",
        "X-Agent-Intent": "craft",
        "X-Agent-Purpose": "conversation",
        "X-Agent-Type": "main",
        "X-Agent-Runtime": "local-agent",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if str(cfg.get("auth_source") or "") == "api-key" or str(cfg.get("api_key") or "").startswith("ck_"):
        key = str(cfg.get("api_key") or token)
        headers["X-API-Key"] = key
        headers["X-User-Id"] = "anonymous_" + key[-8:]
    else:
        uid = str(cfg.get("user_id") or "").strip()
        if uid:
            headers["X-User-Id"] = uid
        ent = str(cfg.get("enterprise_id") or "").strip()
        if ent:
            headers["X-Enterprise-Id"] = ent
            headers["X-Tenant-Id"] = ent
    return headers


def _now_ms() -> int:
    return int(time.time() * 1000)


def _normalize_tokens(data: dict[str, Any], prev: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 /v2/plugin/auth/token(/refresh) 的 data 统一成内部字段（时间均为毫秒时间戳）。"""
    src = data if isinstance(data, dict) else {}
    if "accessToken" not in src and isinstance(src.get("auth"), dict):
        src = {**src["auth"], **{k: v for k, v in src.items() if k != "auth"}}
    old = prev or {}
    access = str(src.get("accessToken") or src.get("access_token") or old.get("access_token") or "")
    refresh = str(src.get("refreshToken") or src.get("refresh_token") or old.get("refresh_token") or "")

    def _ms(val: Any, seconds: Any, old_val: Any) -> int | None:
        if isinstance(val, (int, float)) and val > 0:
            iv = int(val)
            return iv if iv > 10_000_000_000 else iv * 1000
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.isdigit():
                iv = int(s)
                return iv if iv > 10_000_000_000 else iv * 1000
            try:
                from datetime import datetime

                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                return int(dt.timestamp() * 1000)
            except ValueError:
                pass
        if isinstance(seconds, (int, float)) and seconds > 0:
            return _now_ms() + int(seconds * 1000)
        if str(seconds or "").isdigit():
            return _now_ms() + int(str(seconds)) * 1000
        return old_val if isinstance(old_val, (int, float)) else None

    expires_at = _ms(src.get("expiresAt"), src.get("expiresIn") or src.get("expires_in"), old.get("expires_at"))
    refresh_expires_at = _ms(
        src.get("refreshExpiresAt"), src.get("refreshExpiresIn") or src.get("refresh_expires_in"), old.get("refresh_expires_at")
    )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": str(src.get("tokenType") or src.get("token_type") or old.get("token_type") or "Bearer"),
        "domain": str(src.get("domain") or old.get("domain") or DEFAULT_DOMAIN),
        "expires_at": expires_at,
        "refresh_expires_at": refresh_expires_at,
    }


def _extract_account(data: Any) -> dict[str, Any]:
    """从账号接口返回里取规范化账号信息（uid / nickname / enterpriseId）。"""
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("account"), dict):
        merged = {**data["account"], **{k: v for k, v in data.items() if k != "account"}}
        data = merged
    uid = data.get("uid") or data.get("userId") or data.get("user_id") or data.get("id") or ""
    nickname = data.get("nickname") or data.get("nickName") or data.get("name") or data.get("username") or ""
    enterprise_id = data.get("enterpriseId") or data.get("enterprise_id") or data.get("tenantId") or ""
    return {
        "uid": str(uid or ""),
        "nickname": str(nickname or ""),
        "enterprise_id": str(enterprise_id or ""),
        "type": str(data.get("type") or ""),
    }


async def workbuddy_start_login(endpoint: str = DEFAULT_ENDPOINT) -> dict[str, str]:
    """申请一个登录 state，返回 {state, auth_url}；auth_url 给用户浏览器打开。"""
    base = endpoint.rstrip("/")
    url = f"{base}/v2/plugin/auth/state?platform=workbuddy"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json={}, headers=_no_auth_headers())
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"连接 WorkBuddy 登录接口失败: {e}") from e
    try:
        data = r.json()
    except ValueError as e:
        raise RuntimeError(f"WorkBuddy 登录接口返回非 JSON（HTTP {r.status_code}）") from e
    if r.status_code >= 400 or data.get("code") not in (0, None):
        raise RuntimeError(f"WorkBuddy 申请登录 state 失败: {data.get('msg') or data.get('message') or r.status_code}")
    block = data.get("data") or {}
    state = str(block.get("state") or "").strip()
    auth_url = str(block.get("authUrl") or block.get("auth_url") or "").strip()
    if not state or not auth_url:
        raise RuntimeError("WorkBuddy 登录接口没有返回 state / authUrl")
    # 和官方 CLI 一致：补上客户端版本与登录会话 id，便于服务端风控关联
    sep = "&" if "?" in auth_url else "?"
    if "version=" not in auth_url:
        auth_url += f"{sep}version={CLIENT_APP_VERSION}"
    if "loginSessionId=" not in auth_url:
        import secrets as _secrets

        auth_url += f"&loginSessionId={_secrets.token_hex(8)}"
    return {"state": state, "auth_url": auth_url}


async def workbuddy_poll_login(state: str, endpoint: str = DEFAULT_ENDPOINT) -> dict[str, Any]:
    """轮询登录结果：返回 {"status": "pending"} 或 {"status": "done", "tokens", "account"} 或 {"status": "error", "message"}。"""
    base = endpoint.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{base}/v2/plugin/auth/token?state={state}", headers=_no_auth_headers())
            try:
                data = r.json()
            except ValueError:
                return {"status": "error", "message": f"WorkBuddy 查询登录结果返回非 JSON（HTTP {r.status_code}）"}
            code = data.get("code")
            if code == PENDING_CODE:
                return {"status": "pending"}
            if r.status_code >= 400 or code not in (0, None):
                return {"status": "error", "message": str(data.get("msg") or data.get("message") or f"HTTP {r.status_code}")}
            tokens = _normalize_tokens(data.get("data") or {})
            if not tokens["access_token"]:
                return {"status": "pending"}
            account: dict[str, Any] = {}
            try:
                ar = await client.get(
                    f"{base}/v2/plugin/login/account?state={state}",
                    headers={**_api_headers({"access_token": tokens["access_token"], "domain": tokens["domain"]})},
                )
                adata = ar.json()
                if adata.get("code") in (0, None) and adata.get("data") is not None:
                    account = _extract_account(adata.get("data"))
            except Exception:  # noqa: BLE001
                account = {}
            if not account.get("uid"):
                try:
                    ar = await client.get(
                        f"{base}/v2/plugin/accounts",
                        headers={**_api_headers({"access_token": tokens["access_token"], "domain": tokens["domain"]})},
                    )
                    adata = ar.json()
                    if adata.get("code") in (0, None):
                        account = _extract_account(adata.get("data"))
                except Exception:  # noqa: BLE001
                    pass
            if account.get("enterprise_id"):
                # 有些部署的登录账号挂在企业下，补一次带企业头的查询以拿到完整昵称
                try:
                    ar = await client.get(
                        f"{base}/v2/plugin/login/account?state={state}",
                        headers=_api_headers(
                            {"access_token": tokens["access_token"], "domain": tokens["domain"], "enterprise_id": account["enterprise_id"]}
                        ),
                    )
                    adata = ar.json()
                    if adata.get("code") in (0, None) and adata.get("data") is not None:
                        more = _extract_account(adata.get("data"))
                        if more.get("nickname"):
                            account["nickname"] = more["nickname"]
                        if more.get("uid"):
                            account["uid"] = more["uid"]
                except Exception:  # noqa: BLE001
                    pass
            return {"status": "done", "tokens": tokens, "account": account}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "message": str(e)}


async def workbuddy_validate_api_key(api_key: str, endpoint: str = DEFAULT_ENDPOINT) -> tuple[bool, str, list[str]]:
    """校验 API Key（走 /v3/config），成功时顺便返回可用模型列表。"""
    cfg = {"auth_source": "api-key", "api_key": api_key, "base_url": endpoint}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{endpoint.rstrip('/')}/v3/config", headers=_api_headers(cfg))
    except Exception as e:  # noqa: BLE001
        return False, f"连接 WorkBuddy 接口失败: {e}", []
    if r.status_code >= 400:
        msg = ""
        try:
            data = r.json()
            msg = str(data.get("msg") or data.get("message") or "")
        except ValueError:
            msg = r.text[:200]
        if r.status_code == 401:
            return False, "API Key 无效或已过期，请到 workbuddy.cn 个人资料页确认", []
        if r.status_code == 403:
            return False, f"API Key 无权限（个人账号的长期 API Key 需要付费订阅）: {msg}", []
        return False, f"WorkBuddy 校验失败（HTTP {r.status_code}）: {msg}", []
    try:
        data = r.json()
    except ValueError:
        return False, "WorkBuddy /v3/config 返回非 JSON", []
    if isinstance(data, dict) and data.get("code") not in (None, 0):
        return False, str(data.get("msg") or data.get("message") or "WorkBuddy 校验失败"), []
    from revgate_adapters.workbuddy import extract_model_ids

    return True, "ok", extract_model_ids(data)


async def workbuddy_fetch_models(cfg: dict[str, Any]) -> list[str]:
    """按渠道已有凭据拉 /v3/config 的模型列表（失败返回空列表）。"""
    base = str(cfg.get("base_url") or DEFAULT_ENDPOINT).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{base}/v3/config", headers=_api_headers(cfg))
        if r.status_code >= 400:
            return []
        data = r.json()
        if isinstance(data, dict) and data.get("code") not in (None, 0):
            return []
        from revgate_adapters.workbuddy import extract_model_ids

        return extract_model_ids(data)
    except Exception:  # noqa: BLE001
        return []


class WorkBuddyTokenRefresher:
    """WorkBuddy OAuth 令牌自动续期器（与 DeepSeekTokenRefresher 同样由服务层/看门狗回调）。"""

    def __init__(self, db: Database, *, config=None, min_interval: float = 60.0):
        self.db = db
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
            refresh_token = str(cfg.get("refresh_token") or "").strip()
            if not refresh_token:
                return False, "no_refresh_token"
            base = str(cfg.get("base_url") or DEFAULT_ENDPOINT).rstrip("/")
            domain = str(cfg.get("domain") or DEFAULT_DOMAIN)
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": _user_agent(),
                "X-Domain": domain,
                "X-Refresh-Token": refresh_token,
                "X-Auth-Refresh-Source": "plugin",
            }
            ent = str(cfg.get("enterprise_id") or "").strip()
            if ent:
                headers["X-Enterprise-Id"] = ent
                headers["X-Tenant-Id"] = ent
            try:
                async with httpx.AsyncClient(timeout=25) as client:
                    r = await client.post(f"{base}/v2/plugin/auth/token/refresh", json={}, headers=headers)
            except Exception as e:  # noqa: BLE001
                log.warning("workbuddy refresh network error channel=%s: %s", channel_id, e)
                return False, f"refresh network error: {e}"
            try:
                data = r.json()
            except ValueError:
                data = {}
            code = data.get("code") if isinstance(data, dict) else None
            if r.status_code >= 400 or code not in (0, None):
                msg = ""
                if isinstance(data, dict):
                    msg = str(data.get("msg") or data.get("message") or "")
                msg = msg or f"HTTP {r.status_code}"
                await self._record_error(
                    channel_id,
                    f"WorkBuddy 登录已失效（{msg}）：请到控制台「我的 WorkBuddy」重新登录",
                )
                log.info("workbuddy refresh failed channel=%s: %s", channel_id, msg)
                return False, "relogin_required"
            tokens = _normalize_tokens(data.get("data") or {}, prev=cfg)
            if not tokens["access_token"]:
                await self._record_error(channel_id, "WorkBuddy 续期返回空令牌：请到控制台「我的 WorkBuddy」重新登录")
                return False, "relogin_required"
            async with self.db.session() as s:
                ch = await s.get(Channel, channel_id)
                if ch is None:
                    return False, "channel not found"
                try:
                    cur = json.loads(ch.config or "{}")
                except ValueError:
                    cur = {}
                cur["access_token"] = tokens["access_token"]
                cur["refresh_token"] = tokens["refresh_token"]
                cur["expires_at"] = tokens["expires_at"]
                cur["refresh_expires_at"] = tokens["refresh_expires_at"]
                ch.config = json.dumps(cur, ensure_ascii=False)
                ch.healthy = True
                ch.fail_count = 0
                ch.last_error = None
                ch.last_test_at = utcnow()
                await s.commit()
            self._last_ok[channel_id] = time.monotonic()
            log.info("workbuddy 自动续期成功 channel=%s", channel_id)
            return True, "refreshed"

    async def _record_error(self, channel_id: int, message: str) -> None:
        async with self.db.session() as s:
            ch = await s.get(Channel, channel_id)
            if ch is None:
                return
            ch.last_error = message[:2000]
            await s.commit()


async def refresh_channel_by_id(db: Database, channel_id: int) -> tuple[bool, str]:
    """一次性续期（测试/脚本用）。"""
    return await WorkBuddyTokenRefresher(db, min_interval=0).refresh(channel_id)
