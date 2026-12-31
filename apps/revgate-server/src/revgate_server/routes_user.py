"""用户控制台 API：/api/*，账号密码登录（Cookie 会话），每人独立令牌 / 渠道 / DeepSeek 绑定 / 用量日志。

隔离模型：
- 用户注册后拥有自己的 API Key；用户的 Key 只能路由到「自己的渠道」+「系统共享渠道（owner_user_id 为空）」；
- 用户自己的渠道（如自己登录的 DeepSeek 网页账号）对其他用户的 Key 不可见；
- 日志 / 用量只统计自己的 Key。
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import secrets
import time
from datetime import timedelta
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import case, func, or_, select

from revgate_core import (
    ApiKey,
    Channel,
    RequestLog,
    User,
    UserSession,
    hash_key,
    hash_password,
    mask_key,
    new_api_key,
    new_session_token,
    verify_password,
)
from revgate_core.models import utcnow

from . import deepseek_browser as dsb
from . import doubao_browser as dbb
from .workbuddy_auth import (
    workbuddy_fetch_models,
    workbuddy_poll_login,
    workbuddy_start_login,
    workbuddy_validate_api_key,
)
from .deepseek_auth import (
    DeepSeekLoginError,
    deepseek_password_login,
    deepseek_validate_token,
    encrypt_password,
    load_secret_key,
    save_state_file,
)
from .schemas import KeyCreate, KeyUpdate

router = APIRouter(prefix="/api")

COOKIE_NAME = "revgate_session"
SESSION_DAYS = 30
SESSION_TOUCH_SECONDS = 300
CAPTCHA_TTL_SECONDS = 300
LOGIN_FAIL_WINDOW = 600
LOGIN_FAIL_LIMIT = 5

_CAPTCHAS: dict[str, tuple[str, float]] = {}
_LOGIN_FAILS: dict[str, list[float]] = {}
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def _as_utc(dt):
    from datetime import timezone

    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cookie_secure(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        return xff.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]


def _set_session_cookie(resp: Response, request: Request, token: str) -> None:
    resp.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        path="/",
    )


# ---------------------------------------------------------------- 图形验证码
def _purge_captchas() -> None:
    now = time.time()
    for k in [k for k, (_, exp) in _CAPTCHAS.items() if exp < now]:
        _CAPTCHAS.pop(k, None)


def _new_captcha() -> dict:
    _purge_captchas()
    code = "".join(secrets.choice(_CAPTCHA_ALPHABET) for _ in range(4))
    cid = secrets.token_urlsafe(18)
    _CAPTCHAS[cid] = (code, time.time() + CAPTCHA_TTL_SECONDS)
    if len(_CAPTCHAS) > 5000:
        # 极端情况兜底，丢掉最旧的一半，防止内存无限增长
        for k in list(_CAPTCHAS)[:2500]:
            _CAPTCHAS.pop(k, None)
    colors = ["#1d4ed8", "#0f766e", "#7c3aed", "#b45309", "#be123c", "#0369a1"]
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="44" viewBox="0 0 128 44">',
        '<rect width="128" height="44" rx="8" fill="#f8fafc"/>',
    ]
    for _ in range(5):
        x1, y1 = random.randint(0, 128), random.randint(0, 44)
        x2, y2 = random.randint(0, 128), random.randint(0, 44)
        parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#cbd5e1" stroke-width="1" opacity="0.7"/>'
        )
    for i, ch in enumerate(code):
        x = 14 + i * 28 + random.randint(-2, 2)
        y = 30 + random.randint(-3, 3)
        rot = random.randint(-16, 16)
        parts.append(
            f'<text x="{x}" y="{y}" font-family="Arial,Helvetica,sans-serif" font-size="24" font-weight="700" '
            f'fill="{random.choice(colors)}" transform="rotate({rot} {x} {y})">{ch}</text>'
        )
    parts.append(
        '<circle cx="12" cy="8" r="1.5" fill="#94a3b8"/><circle cx="112" cy="34" r="1.5" fill="#94a3b8"/>'
    )
    parts.append("</svg>")
    svg = "".join(parts)
    image = "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return {"id": cid, "image": image, "expires_in": CAPTCHA_TTL_SECONDS}


def _verify_captcha(captcha_id: str, captcha_code: str) -> bool:
    cid = str(captcha_id or "").strip()
    code = str(captcha_code or "").strip().upper()
    if not cid or not code:
        return False
    entry = _CAPTCHAS.pop(cid, None)
    if entry is None:
        return False
    expect, exp = entry
    if exp < time.time():
        return False
    return secrets.compare_digest(expect.upper(), code)


@router.get("/auth/captcha")
async def get_captcha() -> dict:
    return _new_captcha()


# ---------------------------------------------------------------- 登录限流
def _rate_key(request: Request, identifier: str) -> str:
    return f"{_client_ip(request)}:{identifier.lower()}"


def _check_rate_limit(key: str) -> None:
    now = time.time()
    tries = [t for t in _LOGIN_FAILS.get(key, []) if now - t < LOGIN_FAIL_WINDOW]
    if tries:
        _LOGIN_FAILS[key] = tries
    else:
        _LOGIN_FAILS.pop(key, None)
    if len(tries) >= LOGIN_FAIL_LIMIT:
        wait = max(1, int(LOGIN_FAIL_WINDOW - (now - tries[0])))
        raise HTTPException(status_code=429, detail=f"登录失败次数过多，请 {wait} 秒后再试")


def _record_login_fail(key: str) -> None:
    _LOGIN_FAILS.setdefault(key, []).append(time.time())


async def get_current_user(request: Request) -> User:
    raw = request.cookies.get(COOKIE_NAME) or ""
    if not raw:
        raise HTTPException(status_code=401, detail="未登录")
    db = request.app.state.db
    async with db.session() as s:
        sess = (
            await s.execute(select(UserSession).where(UserSession.token_hash == hash_key(raw)))
        ).scalar_one_or_none()
        if sess is None:
            raise HTTPException(status_code=401, detail="未登录或登录已过期")
        now = utcnow()
        if _as_utc(sess.expires_at) < now:
            await s.delete(sess)
            await s.commit()
            raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
        user = await s.get(User, sess.user_id)
        if user is None or not user.enabled:
            raise HTTPException(status_code=403, detail="账号已停用")
        # 滑动过期：定期续命并记录最近活跃时间（不必每个请求都写库）
        last = _as_utc(sess.last_seen_at) if sess.last_seen_at else None
        if last is None or (now - last).total_seconds() > SESSION_TOUCH_SECONDS:
            sess.last_seen_at = now
            sess.expires_at = now + timedelta(days=SESSION_DAYS)
            await s.commit()
        return user


async def _issue_session(request: Request, resp: Response, user: User) -> None:
    raw = new_session_token()
    now = utcnow()
    db = request.app.state.db
    async with db.session() as s:
        s.add(
            UserSession(
                token_hash=hash_key(raw),
                user_id=user.id,
                expires_at=now + timedelta(days=SESSION_DAYS),
                last_seen_at=now,
                user_agent=(request.headers.get("user-agent") or "")[:250] or None,
                ip=_client_ip(request) or None,
            )
        )
        await s.commit()
    _set_session_cookie(resp, request, raw)


@router.post("/auth/register")
async def register(request: Request, response: Response, body: dict) -> dict:
    username = str(body.get("username") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    if not (3 <= len(username) <= 32):
        raise HTTPException(status_code=400, detail="用户名长度需 3-32 位")
    if any(c in username for c in " /\\:@?#"):
        raise HTTPException(status_code=400, detail="用户名不能包含空格或特殊字符")
    if not email or len(email) > 128 or not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="请输入有效的邮箱地址")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="密码至少 8 位")
    db = request.app.state.db
    async with db.session() as s:
        exists = (await s.execute(select(User).where(User.username == username))).scalar_one_or_none()
        if exists is not None:
            raise HTTPException(status_code=400, detail="用户名已被占用")
        mail_used = (
            await s.execute(select(User).where(func.lower(User.email) == email))
        ).scalar_one_or_none()
        if mail_used is not None:
            raise HTTPException(status_code=400, detail="邮箱已被注册")
        # 默认审批通过：注册即可用；管理员仍可在后台停用/删除
        user = User(
            username=username,
            email=email,
            password_hash=hash_password(password),
            role="user",
            enabled=True,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
    await _issue_session(request, response, user)
    return {"ok": True, "username": user.username, "email": user.email, "role": user.role}


@router.post("/auth/login")
async def login(request: Request, response: Response, body: dict) -> dict:
    identifier = str(
        body.get("username") or body.get("account") or body.get("identifier") or body.get("email") or ""
    ).strip()
    password = str(body.get("password") or "")
    captcha_id = str(body.get("captcha_id") or "")
    captcha_code = str(body.get("captcha_code") or "")
    rate_key = _rate_key(request, identifier)
    _check_rate_limit(rate_key)
    if not identifier or not password:
        raise HTTPException(status_code=400, detail="请输入用户名或邮箱和密码")
    if not _verify_captcha(captcha_id, captcha_code):
        _record_login_fail(rate_key)
        raise HTTPException(status_code=400, detail="验证码错误或已过期，请刷新后重试")
    db = request.app.state.db
    async with db.session() as s:
        user = (
            await s.execute(
                select(User).where(
                    or_(User.username == identifier, func.lower(User.email) == identifier.lower())
                )
            )
        ).scalar_one_or_none()
    if user is None or not verify_password(password, user.password_hash):
        _record_login_fail(rate_key)
        raise HTTPException(status_code=401, detail="账号或密码错误")
    if not user.enabled:
        raise HTTPException(status_code=403, detail="账号已停用，请联系管理员")
    _LOGIN_FAILS.pop(rate_key, None)
    await _issue_session(request, response, user)
    return {"ok": True, "username": user.username, "email": user.email, "role": user.role}


@router.post("/auth/logout")
async def logout(request: Request, response: Response) -> dict:
    raw = request.cookies.get(COOKIE_NAME) or ""
    if raw:
        db = request.app.state.db
        async with db.session() as s:
            sess = (
                await s.execute(select(UserSession).where(UserSession.token_hash == hash_key(raw)))
            ).scalar_one_or_none()
            if sess is not None:
                await s.delete(sess)
                await s.commit()
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
async def me(request: Request, user: User = Depends(get_current_user)) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        keys = (await s.execute(select(func.count(ApiKey.id)).where(ApiKey.user_id == user.id))).scalar_one()
        channels = (await s.execute(select(func.count(Channel.id)).where(Channel.owner_user_id == user.id))).scalar_one()
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "role": user.role,
        "keys": int(keys or 0),
        "channels": int(channels or 0),
    }


# ---------------------------------------------------------------- 会话设备 / 修改密码
@router.get("/me/sessions")
async def list_my_sessions(request: Request, user: User = Depends(get_current_user)) -> dict:
    raw = request.cookies.get(COOKIE_NAME) or ""
    current_hash = hash_key(raw) if raw else ""
    db = request.app.state.db
    async with db.session() as s:
        rows = (
            await s.execute(
                select(UserSession)
                .where(UserSession.user_id == user.id)
                .order_by(UserSession.id.desc())
            )
        ).scalars().all()
    items = []
    now = utcnow()
    for r in rows:
        if _as_utc(r.expires_at) < now:
            continue
        items.append(
            {
                "id": r.id,
                "current": secrets.compare_digest(r.token_hash, current_hash) if current_hash else False,
                "ip": r.ip or "",
                "user_agent": r.user_agent or "",
                "created_at": _iso(r.created_at),
                "last_seen_at": _iso(r.last_seen_at or r.created_at),
                "expires_at": _iso(r.expires_at),
            }
        )
    return {"items": items}


@router.delete("/me/sessions/{session_id}")
async def delete_my_session(session_id: int, request: Request, response: Response, user: User = Depends(get_current_user)) -> dict:
    raw = request.cookies.get(COOKIE_NAME) or ""
    current_hash = hash_key(raw) if raw else ""
    db = request.app.state.db
    async with db.session() as s:
        sess = await s.get(UserSession, session_id)
        if sess is None or sess.user_id != user.id:
            raise HTTPException(status_code=404, detail="会话不存在")
        is_current = bool(current_hash) and secrets.compare_digest(sess.token_hash, current_hash)
        await s.delete(sess)
        await s.commit()
    if is_current:
        response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.post("/me/sessions/revoke-others")
async def revoke_other_sessions(request: Request, user: User = Depends(get_current_user)) -> dict:
    raw = request.cookies.get(COOKIE_NAME) or ""
    current_hash = hash_key(raw) if raw else ""
    db = request.app.state.db
    async with db.session() as s:
        rows = (
            await s.execute(select(UserSession).where(UserSession.user_id == user.id))
        ).scalars().all()
        revoked = 0
        for r in rows:
            if current_hash and secrets.compare_digest(r.token_hash, current_hash):
                continue
            await s.delete(r)
            revoked += 1
        await s.commit()
    return {"ok": True, "revoked": revoked}


@router.post("/me/password")
async def change_my_password(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    old_password = str(body.get("old_password") or "")
    new_password = str(body.get("new_password") or "")
    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="新密码至少 8 位")
    if not verify_password(old_password, user.password_hash):
        raise HTTPException(status_code=400, detail="原密码错误")
    raw = request.cookies.get(COOKIE_NAME) or ""
    current_hash = hash_key(raw) if raw else ""
    db = request.app.state.db
    async with db.session() as s:
        db_user = await s.get(User, user.id)
        if db_user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        db_user.password_hash = hash_password(new_password)
        rows = (
            await s.execute(select(UserSession).where(UserSession.user_id == user.id))
        ).scalars().all()
        for r in rows:
            if current_hash and secrets.compare_digest(r.token_hash, current_hash):
                continue
            await s.delete(r)
        await s.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 用户自己的 API Key
# ---------------------------------------------------------------------------


def _user_key_out(k: ApiKey) -> dict:
    return {
        "id": k.id,
        "name": k.name,
        "key_preview": k.key_preview,
        "key": getattr(k, "key_plain", None) or "",
        "enabled": k.enabled,
        "request_count": k.request_count,
        "quota_tokens": k.quota_tokens,
        "used_tokens": k.used_tokens,
        "rpm_limit": k.rpm_limit,
        "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
        "created_at": k.created_at.isoformat() if k.created_at else None,
    }


@router.get("/me/keys")
async def list_my_keys(request: Request, user: User = Depends(get_current_user)) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        rows = (
            await s.execute(select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.id.desc()))
        ).scalars().all()
    return {"items": [_user_key_out(k) for k in rows]}


@router.post("/me/keys")
async def create_my_key(request: Request, body: KeyCreate, user: User = Depends(get_current_user)) -> dict:
    raw = new_api_key()
    db = request.app.state.db
    async with db.session() as s:
        k = ApiKey(
            name=body.name or f"{user.username}-key",
            user_id=user.id,
            key_hash=hash_key(raw),
            key_preview=mask_key(raw),
            key_plain=raw,
            quota_tokens=body.quota_tokens,
            rpm_limit=body.rpm_limit,
        )
        s.add(k)
        await s.commit()
        await s.refresh(k)
        out = _user_key_out(k)
    out["key"] = raw
    return out


@router.patch("/me/keys/{key_id}")
async def update_my_key(request: Request, key_id: int, body: KeyUpdate, user: User = Depends(get_current_user)) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        k = await s.get(ApiKey, key_id)
        if k is None or k.user_id != user.id:
            raise HTTPException(status_code=404, detail="令牌不存在")
        if body.name is not None:
            k.name = body.name
        if body.enabled is not None:
            k.enabled = body.enabled
        if body.quota_tokens is not None:
            k.quota_tokens = body.quota_tokens
        if body.rpm_limit is not None:
            k.rpm_limit = body.rpm_limit
        await s.commit()
        await s.refresh(k)
        return _user_key_out(k)


@router.post("/me/keys/{key_id}/rotate")
async def rotate_my_key(request: Request, key_id: int, user: User = Depends(get_current_user)) -> dict:
    """重置令牌：生成新明文并作废旧 Key（老数据没有明文时也能用它拿回可复制的令牌）。"""
    db = request.app.state.db
    async with db.session() as s:
        k = await s.get(ApiKey, key_id)
        if k is None or k.user_id != user.id:
            raise HTTPException(status_code=404, detail="令牌不存在")
        raw = new_api_key()
        k.key_hash = hash_key(raw)
        k.key_preview = mask_key(raw)
        k.key_plain = raw
        await s.commit()
        await s.refresh(k)
        out = _user_key_out(k)
    out["key"] = raw
    return out


@router.delete("/me/keys/{key_id}")
async def delete_my_key(request: Request, key_id: int, user: User = Depends(get_current_user)) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        k = await s.get(ApiKey, key_id)
        if k is None or k.user_id != user.id:
            raise HTTPException(status_code=404, detail="令牌不存在")
        await s.delete(k)
        await s.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 我的渠道（自己绑定的 DeepSeek）
# ---------------------------------------------------------------------------

DEEPSEEK_WEB_DEFAULT_MODELS = [
    "web-deepseek",
    "web-deepseek-think",
    "web-deepseek-search",
    "web-deepseek-search-think",
    "web-deepseek-pro",
]
DEEPSEEK_WEB_DEFAULT_MAPPING = {
    "deepseek-chat": "web-deepseek-think",
    "deepseek-reasoner": "web-deepseek-pro",
}

def _public_channel(c: Channel) -> dict:
    try:
        cfg = json.loads(c.config or "{}")
    except ValueError:
        cfg = {}
    for _k in ("user_token", "access_token", "refresh_token", "api_key", "cookie"):
        if cfg.get(_k):
            t = str(cfg[_k])
            cfg[_k] = t[:10] + "..." + t[-4:] if len(t) > 16 else "***"
    cfg.pop("login_password", None)
    # DeepSeek 已停用密码自动重登（会把同账号手机端挤下线）；WorkBuddy 的 OAuth refresh_token 可自动续期
    auto_refresh = bool(cfg.get("refresh_token")) if c.type == "workbuddy" else False
    return {
        "id": c.id,
        "name": c.name,
        "type": c.type,
        "config": cfg,
        "auto_refresh": auto_refresh,
        "models": json.loads(c.models or "[]"),
        "model_mapping": json.loads(c.model_mapping or "{}"),
        "enabled": c.enabled,
        "healthy": c.healthy,
        "fail_count": c.fail_count,
        "last_error": c.last_error,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


@router.get("/me/channels")
async def list_my_channels(request: Request, user: User = Depends(get_current_user)) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        rows = (
            await s.execute(
                select(Channel).where(Channel.owner_user_id == user.id).order_by(Channel.id)
            )
        ).scalars().all()
    return {"items": [_public_channel(c) for c in rows]}


async def _upsert_deepseek_channel(
    request: Request, user: User, token: str, *, creds: tuple[str, str] | None = None
) -> Channel:
    """把已验证的 userToken 写入（新建或更新）归属该用户的 deepseek-web 渠道。

    ``creds=(email, password)`` 时把邮箱 + 加密后的密码一并存进渠道配置，
    之后 userToken 过期会自动用它们重新登录续期；不传则保留渠道里已有的凭据。
    """
    cfg_app = request.app.state.config
    pow_wasm = (cfg_app.adapter_defaults("deepseek-web").get("pow_wasm")) or "/app/data/sha3_wasm_bg.wasm"
    channel_config: dict[str, Any] = {
        "user_token": token,
        "pow_wasm": pow_wasm,
        "base_url": "https://chat.deepseek.com",
        "models": DEEPSEEK_WEB_DEFAULT_MODELS,
        "max_cached_sessions": 8,
        "timeout": 600,
    }
    if creds is not None:
        account, password = creds
        channel_config["login_account"] = account.strip()
        channel_config["login_password"] = encrypt_password(password, load_secret_key(cfg_app))
    db = request.app.state.db
    async with db.session() as s:
        ch = (
            await s.execute(
                select(Channel)
                .where(Channel.owner_user_id == user.id, Channel.type == "deepseek-web")
                .order_by(Channel.id)
            )
        ).scalars().first()
        if ch is None:
            name = f"deepseek-{user.username}"[:64]
            exists = (await s.execute(select(Channel).where(Channel.name == name))).scalar_one_or_none()
            if exists is not None:
                name = f"{name}-{secrets.token_hex(2)}"[:64]
            ch = Channel(
                name=name,
                type="deepseek-web",
                owner_user_id=user.id,
                config=json.dumps(channel_config, ensure_ascii=False),
                models=json.dumps(DEEPSEEK_WEB_DEFAULT_MODELS, ensure_ascii=False),
                model_mapping=json.dumps(DEEPSEEK_WEB_DEFAULT_MAPPING, ensure_ascii=False),
                priority=10,
                weight=1,
                enabled=True,
                healthy=True,
            )
            s.add(ch)
        else:
            # 这次没带凭据（粘贴 token / 扫码）时，保留渠道里已保存的邮箱密码，别把自动续期弄丢
            if creds is None:
                try:
                    old_cfg = json.loads(ch.config or "{}")
                except ValueError:
                    old_cfg = {}
                for k in ("login_account", "login_email", "login_password"):
                    if old_cfg.get(k):
                        channel_config[k] = old_cfg[k]
            ch.config = json.dumps(channel_config, ensure_ascii=False)
            ch.enabled = True
            ch.healthy = True
            ch.fail_count = 0
            ch.last_error = None
            if not json.loads(ch.models or "[]"):
                ch.models = json.dumps(DEEPSEEK_WEB_DEFAULT_MODELS, ensure_ascii=False)
        await s.commit()
        await s.refresh(ch)
        return ch


# ---------------------------------------------------------------------------
# 账号密码登录绑定：无头浏览器走 chat.deepseek.com 的「密码登录」，DeepSeek 会要求
# 短信二次验证（MFA_VERIFICATION_CODE_REQUIRED）—— 这里把浏览器会话保留在内存里，
# 前端先收验证码 → 再提交 /me/deepseek/login/mfa 完成登录，成功后保存浏览器会话存档供续期用。
# ---------------------------------------------------------------------------

_PWD_SESSIONS: dict[str, dict[str, Any]] = {}
PWD_TTL = 600.0  # 秒；从拉起浏览器开始，超时自动关闭


def _mask_account(account: str) -> str:
    acc = (account or "").strip()
    if "@" in acc:
        name, _, domain = acc.partition("@")
        return f"{name[:2]}***@{domain}"
    digits = "".join(ch for ch in acc if ch.isdigit())
    if len(digits) >= 7:
        return f"+86 {digits[:3]}****{digits[-4:]}"
    return acc


async def _pwd_close(sess: dict[str, Any] | None) -> None:
    if not sess:
        return
    try:
        await dsb.close_engine(sess.get("engine"))
    except Exception:  # noqa: BLE001
        pass


async def _pwd_cleanup_user(user_id: int) -> None:
    for sid, sess in list(_PWD_SESSIONS.items()):
        if sess.get("user_id") == user_id:
            _PWD_SESSIONS.pop(sid, None)
            await _pwd_close(sess)


async def _pwd_gc() -> None:
    now = time.monotonic()
    for sid, sess in list(_PWD_SESSIONS.items()):
        if now - float(sess.get("created") or 0) > PWD_TTL:
            _PWD_SESSIONS.pop(sid, None)
            await _pwd_close(sess)


def _captcha_payload(cap: dict[str, Any] | None) -> dict[str, Any] | None:
    if not cap:
        return None
    return {"prompt": str(cap.get("prompt") or ""), "image": str(cap.get("image") or "")}


def _require_pwd_session(sid: str, user_id: int) -> dict[str, Any]:
    sess = _PWD_SESSIONS.get(sid)
    if sess is None or sess.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="登录会话不存在或已过期，请重新用账号密码登录")
    if time.monotonic() - float(sess.get("created") or 0) > PWD_TTL:
        _PWD_SESSIONS.pop(sid, None)
        raise HTTPException(status_code=404, detail="登录会话已过期（超过 10 分钟），请重新用账号密码登录")
    return sess


async def _finish_pwd_bind(request: Request, user: User, sess: dict[str, Any], token: str) -> dict:
    """短信验证通过后：保存浏览器会话存档 + 绑定渠道（同时保存账号与加密密码）。"""
    cfg_app = request.app.state.config
    state: dict[str, Any] = {}
    try:
        state = await dsb.get_storage_state(sess["engine"])
    except Exception:  # noqa: BLE001
        state = {}
    _PWD_SESSIONS.pop(sess.get("id"), None)
    await _pwd_close(sess)
    ch = await _upsert_deepseek_channel(request, user, token, creds=(sess["account"], sess["password"]))
    if state:
        save_state_file(cfg_app, ch.id, state)
    return {"ok": True, "method": "password", "channel": _public_channel(ch)}


@router.post("/me/deepseek/login")
async def bind_deepseek(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    """绑定自己的 DeepSeek 网页账号：手机号/邮箱 + 密码登录换 userToken，或直接粘贴 userToken。

    密码登录若被 DeepSeek 要求短信二次验证，会返回 ``{ok: false, need_mfa: true, session_id}``，
    前端接着调 ``/me/deepseek/login/mfa`` 提交验证码即可。绑定成功后自动创建 / 更新归属自己的 deepseek-web 渠道。
    """
    account = str(body.get("account") or body.get("email") or body.get("phone") or "").strip()
    password = str(body.get("password") or "")
    pasted = str(body.get("user_token") or "").strip()

    if pasted:
        err = await deepseek_validate_token(pasted)
        if err:
            raise HTTPException(status_code=400, detail=err)
        ch = await _upsert_deepseek_channel(request, user, pasted)
        return {"ok": True, "method": "token", "channel": _public_channel(ch)}

    if not account or not password:
        raise HTTPException(status_code=400, detail="请填写 DeepSeek 账号（手机号或邮箱）和密码，或粘贴 userToken")

    await _pwd_gc()
    await _pwd_cleanup_user(user.id)
    try:
        engine = await dsb.launch_login_page()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"启动无头浏览器失败: {e}") from e

    sid = secrets.token_urlsafe(18)
    sess: dict[str, Any] = {
        "id": sid,
        "user_id": user.id,
        "created": time.monotonic(),
        "engine": engine,
        "account": account,
        "password": password,
    }
    _PWD_SESSIONS[sid] = sess

    res = await dsb.submit_password(engine, account, password)
    if res.get("status") == "ok" and res.get("token"):
        return await _finish_pwd_bind(request, user, sess, str(res["token"]))
    if res.get("status") == "mfa":
        sent = await dsb.send_mfa_code(engine)
        hint = _mask_account(account)
        if sent.get("need_captcha"):
            return {
                "ok": False, "need_mfa": True, "session_id": sid, "account_hint": hint,
                "captcha": _captcha_payload(sent.get("captcha")),
                "message": "DeepSeek 要求先完成图形验证：请点击图片里的目标图形，验证通过后才会发送短信",
            }
        msg = f"已发送短信验证码到 {hint}" if sent.get("ok") else (sent.get("message") or "请点「重新发送」获取验证码")
        return {"ok": False, "need_mfa": True, "session_id": sid, "account_hint": hint, "message": msg}

    _PWD_SESSIONS.pop(sid, None)
    await _pwd_close(sess)
    raise HTTPException(status_code=400, detail=res.get("message") or "DeepSeek 登录失败")


@router.post("/me/deepseek/login/mfa")
async def bind_deepseek_mfa(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    """提交短信验证码，完成「账号密码登录」绑定。"""
    sid = str(body.get("session_id") or "")
    code = str(body.get("code") or "").strip()
    sess = _PWD_SESSIONS.get(sid)
    if sess is None or sess.get("user_id") != user.id:
        raise HTTPException(status_code=404, detail="登录会话不存在或已过期，请重新用账号密码登录")
    if time.monotonic() - float(sess.get("created") or 0) > PWD_TTL:
        _PWD_SESSIONS.pop(sid, None)
        await _pwd_close(sess)
        raise HTTPException(status_code=404, detail="登录会话已过期（超过 10 分钟），请重新用账号密码登录")
    if not code:
        raise HTTPException(status_code=400, detail="请输入短信验证码")
    res = await dsb.verify_mfa_code(sess["engine"], code)
    if res.get("status") == "ok" and res.get("token"):
        return await _finish_pwd_bind(request, user, sess, str(res["token"]))
    raise HTTPException(status_code=400, detail=res.get("message") or "验证码验证失败")


@router.post("/me/deepseek/login/mfa/resend")
async def bind_deepseek_mfa_resend(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    """重新发送短信验证码（可能又弹出图形验证码）。"""
    sid = str(body.get("session_id") or "")
    sess = _require_pwd_session(sid, user.id)
    sent = await dsb.send_mfa_code(sess["engine"])
    if sent.get("need_captcha"):
        return {"ok": False, "need_captcha": True, "captcha": _captcha_payload(sent.get("captcha")),
                "message": "需要先点击图形验证码"}
    if not sent.get("ok"):
        raise HTTPException(status_code=400, detail=sent.get("message") or "发送验证码失败")
    return {"ok": True, "message": sent.get("message") or "验证码已发送"}


@router.post("/me/deepseek/login/mfa/captcha")
async def bind_deepseek_mfa_captcha(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    """点图形验证码（x/y 为相对验证码图片宽高的 0~1 坐标）。返回 ok 或下一张验证码。"""
    sid = str(body.get("session_id") or "")
    sess = _require_pwd_session(sid, user.id)
    try:
        x = float(body.get("x"))
        y = float(body.get("y"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="验证码坐标无效") from None
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise HTTPException(status_code=400, detail="验证码坐标超出范围")
    r = await dsb.click_captcha_point(sess["engine"], x, y)
    status = r.get("status")
    if status == "captcha":
        return {"ok": False, "need_captcha": True, "captcha": _captcha_payload(r.get("captcha")),
                "message": "没点中或还有下一道，请按提示再点一次"}
    if status in ("ok", "gone"):
        return {"ok": True, "message": "图形验证通过，短信验证码已发送，请查收"}
    raise HTTPException(status_code=400, detail=r.get("message") or "图形验证失败")


# ---------------------------------------------------------------------------
# 微信扫码登录：服务端无头 Chromium 打开 chat.deepseek.com/sign_in，
# 把登录二维码截图给前端展示；轮询 localStorage.userToken，扫完自动绑定渠道。
# ---------------------------------------------------------------------------

_QR_SESSIONS: dict[str, dict[str, Any]] = {}
QR_TTL = 180.0  # 秒；超时自动关闭浏览器
_QR_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


async def _qr_launch() -> dict[str, Any]:
    """启动无头 Chromium 并打开 DeepSeek 登录页。"""
    import shutil

    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    executable = os.environ.get("REVGATE_CHROMIUM_PATH") or shutil.which("chromium") or shutil.which("chromium-browser")
    kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-zygote"],
    }
    if executable:
        kwargs["executable_path"] = executable
    try:
        browser = await pw.chromium.launch(**kwargs)
        context = await browser.new_context(viewport={"width": 1100, "height": 820}, locale="zh-CN", user_agent=_QR_UA)
        page = await context.new_page()
        await page.goto("https://chat.deepseek.com/sign_in", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(2500)
        return {"pw": pw, "browser": browser, "context": context, "page": page}
    except Exception:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass
        raise


async def _qr_screenshot(engine: dict[str, Any]) -> str | None:
    """截取登录二维码卡片（找不到卡片就截整个视口）。返回 data:image/png;base64,..."""
    page = engine["page"]
    try:
        rect = await page.evaluate(
            """() => {
              const leaves = [...document.querySelectorAll('*')].filter(
                (e) => e.children.length === 0 && (e.textContent || '').includes('微信扫码登录')
              );
              if (!leaves.length) return null;
              let el = leaves[0];
              while (el && el.parentElement) {
                const r = el.getBoundingClientRect();
                if (r.width >= 200 && r.height >= 200) break;
                el = el.parentElement;
              }
              if (!el) return null;
              const r = el.getBoundingClientRect();
              if (r.width < 150 || r.height < 150) return null;
              return { x: r.x, y: r.y, width: r.width, height: r.height };
            }"""
        )
        clip = None
        if isinstance(rect, dict):
            pad = 6
            x = max(0, float(rect["x"]) - pad)
            y = max(0, float(rect["y"]) - pad)
            w = float(rect["width"]) + pad * 2
            h = float(rect["height"]) + pad * 2
            clip = {"x": x, "y": y, "width": w, "height": h}
        png = await page.screenshot(clip=clip) if clip else await page.screenshot()
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    except Exception:  # noqa: BLE001
        return None


async def _qr_read_token(engine: dict[str, Any]) -> str:
    """从页面 localStorage.userToken 读取登录后的 token（未登录返回空串）。"""
    try:
        raw = await engine["page"].evaluate(
            """() => {
              try {
                const t = window.localStorage.getItem('userToken') || '';
                return t;
              } catch (e) { return ''; }
            }"""
        )
        raw = str(raw or "").strip()
        if not raw:
            return ""
        # DeepSeek 的 localStorage.userToken 是 JSON 包装：{"value": "<token>" | null, "__version": "0"}
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                val = obj.get("value") if isinstance(obj, dict) else None
                return str(val or "").strip()
            except ValueError:
                return ""
        return raw
    except Exception:  # noqa: BLE001
        return ""


async def _qr_close(sess: dict[str, Any] | None) -> None:
    if not sess or sess.get("closed"):
        return
    sess["closed"] = True
    engine = sess.get("engine") or {}
    for key in ("context", "browser"):
        obj = engine.get(key)
        if obj is not None:
            try:
                await obj.close()
            except Exception:  # noqa: BLE001
                pass
    pw = engine.get("pw")
    if pw is not None:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass


async def _qr_cleanup_user(user_id: int) -> None:
    for sid, sess in list(_QR_SESSIONS.items()):
        if sess.get("user_id") == user_id:
            _QR_SESSIONS.pop(sid, None)
            await _qr_close(sess)


@router.post("/me/deepseek/qr/start")
async def deepseek_qr_start(request: Request, user: User = Depends(get_current_user)) -> dict:
    await _qr_cleanup_user(user.id)
    try:
        engine = await _qr_launch()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"启动无头浏览器失败: {e}") from e
    sid = secrets.token_urlsafe(18)
    sess = {"id": sid, "user_id": user.id, "created": time.monotonic(), "engine": engine, "closed": False}
    _QR_SESSIONS[sid] = sess
    qr = await _qr_screenshot(engine)
    return {"session_id": sid, "qr": qr, "expires_in": int(QR_TTL)}


@router.get("/me/deepseek/qr/{session_id}")
async def deepseek_qr_poll(request: Request, session_id: str, user: User = Depends(get_current_user)) -> dict:
    sess = _QR_SESSIONS.get(session_id)
    if sess is None or sess.get("user_id") != user.id:
        raise HTTPException(status_code=404, detail="二维码会话不存在或已结束，请重新获取")
    if time.monotonic() - sess["created"] > QR_TTL:
        _QR_SESSIONS.pop(session_id, None)
        await _qr_close(sess)
        return {"status": "expired"}
    token = await _qr_read_token(sess["engine"])
    if len(token) >= 20:
        _QR_SESSIONS.pop(session_id, None)
        err = await deepseek_validate_token(token)
        if err:
            await _qr_close(sess)
            return {"status": "error", "message": err}
        await _qr_close(sess)
        ch = await _upsert_deepseek_channel(request, user, token)
        return {"status": "done", "channel": _public_channel(ch)}
    qr = await _qr_screenshot(sess["engine"])
    return {"status": "pending", "qr": qr}


@router.delete("/me/deepseek/qr/{session_id}")
async def deepseek_qr_cancel(request: Request, session_id: str, user: User = Depends(get_current_user)) -> dict:
    sess = _QR_SESSIONS.pop(session_id, None)
    if sess is not None and sess.get("user_id") == user.id:
        await _qr_close(sess)
    return {"ok": True}


# ---------------------------------------------------------------------------
# 我的 DeepSeek：已登录浏览器一键发送 userToken（一次性令牌，跨源 text/plain 回传）
# ---------------------------------------------------------------------------

_DS_BIND_TOKENS: dict[str, dict[str, Any]] = {}
DS_BIND_TOKEN_TTL = 300.0


def _deepseek_bind_script(token: str, base: str) -> str:
    """生成可在已登录 chat.deepseek.com 的 DevTools Console 里直接运行的绑定脚本。"""
    return (
        "(async () => {\n"
        "  const API = " + json.dumps(base.rstrip('/')) + ";\n"
        "  const TOKEN = " + json.dumps(token) + ";\n"
        "  const read = () => {\n"
        "    try {\n"
        "      const raw = window.localStorage.getItem('userToken') || '';\n"
        "      if (!raw) return '';\n"
        "      if (raw.startsWith('{')) { const o = JSON.parse(raw); return (o && o.value) || ''; }\n"
        "      return raw;\n"
        "    } catch (e) { return ''; }\n"
        "  };\n"
        "  let ut = (read() || '').trim();\n"
        "  if (!ut || ut.length < 20) {\n"
        "    ut = (prompt('自动读取 userToken 失败（可能还没登录或页面结构变了）。请在本页 F12 → Application → Local Storage → chat.deepseek.com 复制 userToken 的值粘贴到下面：', ut || '') || '').trim();\n"
        "  }\n"
        "  if (!ut) { console.error('没有拿到 userToken，已取消'); return; }\n"
        "  try {\n"
        "    const res = await fetch(API + '/api/me/deepseek/bind-cookie', {\n"
        "      method: 'POST', headers: { 'Content-Type': 'text/plain' },\n"
        "      body: JSON.stringify({ token: TOKEN, user_token: ut })\n"
        "    });\n"
        "    const d = await res.json().catch(() => ({}));\n"
        "    if (res.ok && d.ok) { console.log('RevGate DeepSeek 绑定成功'); alert('RevGate DeepSeek 绑定成功！可以关闭这个控制台，回到 RevGate 页面查看。'); }\n"
        "    else { console.error('绑定失败', d); alert('绑定失败：' + (d.detail || JSON.stringify(d))); }\n"
        "  } catch (e) { console.error(e); alert('绑定请求失败：' + e); }\n"
        "})();"
    )


@router.post("/me/deepseek/bind-token")
async def deepseek_bind_token(request: Request, user: User = Depends(get_current_user)) -> dict:
    """生成一次性「浏览器一键发送 userToken」令牌，返回可粘进 chat.deepseek.com Console 的脚本。"""
    now = time.monotonic()
    for k, v in list(_DS_BIND_TOKENS.items()):
        if now - float(v.get("created", 0)) > DS_BIND_TOKEN_TTL:
            _DS_BIND_TOKENS.pop(k, None)
    token = secrets.token_urlsafe(24)
    _DS_BIND_TOKENS[token] = {"user_id": user.id, "created": now, "done": False}
    base = os.environ.get("REVGATE_PUBLIC_URL") or "https://revgate.gatsbyzz.site"
    return {"token": token, "expires_in": int(DS_BIND_TOKEN_TTL), "script": _deepseek_bind_script(token, base)}


@router.get("/me/deepseek/bind-token/{token}")
async def deepseek_bind_token_status(token: str, user: User = Depends(get_current_user)) -> dict:
    ent = _DS_BIND_TOKENS.get(token)
    if ent is None or ent.get("user_id") != user.id:
        return {"status": "pending"}
    if ent.get("done"):
        return {"status": "done"}
    if time.monotonic() - float(ent.get("created", 0)) > DS_BIND_TOKEN_TTL:
        _DS_BIND_TOKENS.pop(token, None)
        return {"status": "expired"}
    return {"status": "pending"}


@router.api_route("/me/deepseek/bind-cookie", methods=["POST", "OPTIONS"])
async def deepseek_bind_cookie(request: Request):
    """跨源（chat.deepseek.com 页面脚本）回传 userToken：一次性 token 鉴权，text/plain 免预检。"""
    from fastapi.responses import JSONResponse

    if request.method == "OPTIONS":
        return Response(status_code=204, headers=_CORS_ANY)
    raw = await request.body()
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    token = str(data.get("token") or "").strip()
    user_token = str(data.get("user_token") or "").strip()
    ent = _DS_BIND_TOKENS.get(token)
    if ent is None or ent.get("done"):
        return JSONResponse(status_code=400, content={"detail": "绑定令牌无效或已使用，请回到 RevGate 控制台重新生成脚本"}, headers=_CORS_ANY)
    if time.monotonic() - float(ent.get("created", 0)) > DS_BIND_TOKEN_TTL:
        _DS_BIND_TOKENS.pop(token, None)
        return JSONResponse(status_code=400, content={"detail": "绑定令牌已过期（5 分钟有效），请回到 RevGate 控制台重新生成脚本"}, headers=_CORS_ANY)
    if not user_token:
        return JSONResponse(status_code=400, content={"detail": "脚本没有拿到 userToken（页面可能未登录）"}, headers=_CORS_ANY)
    err = await deepseek_validate_token(user_token)
    if err:
        return JSONResponse(status_code=400, content={"detail": err}, headers=_CORS_ANY)
    db = request.app.state.db
    async with db.session() as s:
        user = await s.get(User, int(ent["user_id"]))
    if user is None:
        return JSONResponse(status_code=400, content={"detail": "用户不存在"}, headers=_CORS_ANY)
    ch = await _upsert_deepseek_channel(request, user, user_token)
    ent["done"] = True
    return JSONResponse(status_code=200, content={"ok": True, "method": "bind-token", "channel": _public_channel(ch)}, headers=_CORS_ANY)


# ---------------------------------------------------------------------------
# 我的 WorkBuddy（腾讯 WorkBuddy 渠道：浏览器授权登录 / API Key）
# ---------------------------------------------------------------------------

WORKBUDDY_DEFAULT_MODELS = [
    "auto",
    "deepseek-v4.1-flash",
    "deepseek-v4-pro",
    "glm-5.4",
    "glm-5.3",
    "kimi-k3.1-pro",
    "kimi-k2.5",
    "minimax-m4",
    "qwen4-max",
    "hy4std",
    "hunyuan-2.0-thinking",
    "fast-model",
    "balanced-model",
    "deep-model",
]
WORKBUDDY_DEFAULT_MAPPING = {"workbuddy": "auto"}
WORKBUDDY_TTL = 600
_WB_SESSIONS: dict[str, dict[str, Any]] = {}


def _wb_cleanup_user(user_id: int) -> None:
    for sid, sess in list(_WB_SESSIONS.items()):
        if sess.get("user_id") == user_id:
            _WB_SESSIONS.pop(sid, None)


async def _upsert_workbuddy_channel(
    request: Request,
    user: User,
    *,
    auth_source: str,
    access_token: str = "",
    refresh_token: str = "",
    expires_at: int | None = None,
    refresh_expires_at: int | None = None,
    api_key: str = "",
    user_id: str = "",
    enterprise_id: str = "",
    models: list[str] | None = None,
) -> Channel:
    """把已验证的 WorkBuddy 凭据写入（新建或更新）归属该用户的 workbuddy 渠道。"""
    model_list = models or WORKBUDDY_DEFAULT_MODELS
    channel_config: dict[str, Any] = {
        "base_url": "https://www.workbuddy.cn",
        "auth_source": auth_source,
        "domain": "www.workbuddy.cn",
        "models": model_list,
        "timeout": 600,
    }
    if auth_source == "api-key":
        channel_config["api_key"] = api_key
    else:
        channel_config["access_token"] = access_token
        if refresh_token:
            channel_config["refresh_token"] = refresh_token
        channel_config["expires_at"] = expires_at
        channel_config["refresh_expires_at"] = refresh_expires_at
        if user_id:
            channel_config["user_id"] = user_id
        if enterprise_id:
            channel_config["enterprise_id"] = enterprise_id
    db = request.app.state.db
    async with db.session() as s:
        ch = (
            await s.execute(
                select(Channel)
                .where(Channel.owner_user_id == user.id, Channel.type == "workbuddy")
                .order_by(Channel.id)
            )
        ).scalars().first()
        if ch is None:
            name = f"workbuddy-{user.username}"[:64]
            exists = (await s.execute(select(Channel).where(Channel.name == name))).scalar_one_or_none()
            if exists is not None:
                name = f"{name}-{secrets.token_hex(2)}"[:64]
            ch = Channel(
                name=name,
                type="workbuddy",
                owner_user_id=user.id,
                config=json.dumps(channel_config, ensure_ascii=False),
                models=json.dumps(model_list, ensure_ascii=False),
                model_mapping=json.dumps(WORKBUDDY_DEFAULT_MAPPING, ensure_ascii=False),
                priority=10,
                weight=1,
                enabled=True,
                healthy=True,
            )
            s.add(ch)
        else:
            ch.config = json.dumps(channel_config, ensure_ascii=False)
            ch.models = json.dumps(model_list, ensure_ascii=False)
            if not (ch.model_mapping and json.loads(ch.model_mapping or "{}")):
                ch.model_mapping = json.dumps(WORKBUDDY_DEFAULT_MAPPING, ensure_ascii=False)
            ch.enabled = True
            ch.healthy = True
            ch.fail_count = 0
            ch.last_error = None
        await s.commit()
        await s.refresh(ch)
        return ch


@router.post("/me/workbuddy/login/start")
async def workbuddy_login_start(request: Request, user: User = Depends(get_current_user)) -> dict:
    """申请 WorkBuddy 授权登录链接（用户在浏览器打开并登录后，前端轮询 /me/workbuddy/login/{sid}）。"""
    _wb_cleanup_user(user.id)
    try:
        r = await workbuddy_start_login()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(e)) from e
    sid = secrets.token_urlsafe(18)
    _WB_SESSIONS[sid] = {
        "user_id": user.id,
        "state": r["state"],
        "auth_url": r["auth_url"],
        "created": time.monotonic(),
    }
    return {"session_id": sid, "auth_url": r["auth_url"], "expires_in": WORKBUDDY_TTL}


@router.get("/me/workbuddy/login/{session_id}")
async def workbuddy_login_poll(request: Request, session_id: str, user: User = Depends(get_current_user)) -> dict:
    sess = _WB_SESSIONS.get(session_id)
    if sess is None or sess.get("user_id") != user.id:
        raise HTTPException(status_code=404, detail="登录会话不存在或已结束，请重新获取登录链接")
    if time.monotonic() - float(sess.get("created") or 0) > WORKBUDDY_TTL:
        _WB_SESSIONS.pop(session_id, None)
        return {"status": "expired"}
    r = await workbuddy_poll_login(sess["state"])
    if r.get("status") == "pending":
        return {"status": "pending"}
    _WB_SESSIONS.pop(session_id, None)
    if r.get("status") != "done":
        return {"status": "error", "message": str(r.get("message") or "WorkBuddy 登录失败")}
    tokens = r.get("tokens") or {}
    account = r.get("account") or {}
    probe_cfg = {
        "auth_source": "oauth",
        "access_token": tokens.get("access_token"),
        "domain": tokens.get("domain") or "www.workbuddy.cn",
        "user_id": account.get("uid") or "",
        "enterprise_id": account.get("enterprise_id") or "",
    }
    models = await workbuddy_fetch_models(probe_cfg)
    ch = await _upsert_workbuddy_channel(
        request,
        user,
        auth_source="oauth",
        access_token=str(tokens.get("access_token") or ""),
        refresh_token=str(tokens.get("refresh_token") or ""),
        expires_at=tokens.get("expires_at"),
        refresh_expires_at=tokens.get("refresh_expires_at"),
        user_id=str(account.get("uid") or ""),
        enterprise_id=str(account.get("enterprise_id") or ""),
        models=models or None,
    )
    return {
        "status": "done",
        "channel": _public_channel(ch),
        "account": {"nickname": str(account.get("nickname") or ""), "uid": str(account.get("uid") or "")},
        "auto_refresh": bool(tokens.get("refresh_token")),
    }


@router.delete("/me/workbuddy/login/{session_id}")
async def workbuddy_login_cancel(session_id: str, user: User = Depends(get_current_user)) -> dict:
    sess = _WB_SESSIONS.pop(session_id, None)
    if sess is not None and sess.get("user_id") != user.id:
        _WB_SESSIONS.pop(session_id, None)
    return {"ok": True}


@router.post("/me/workbuddy/api-key")
async def workbuddy_bind_api_key(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    """用 WorkBuddy API Key 绑定渠道（个人账号长期 API Key 需要付费订阅）。"""
    api_key = str(body.get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请填写 WorkBuddy API Key")
    ok, msg, models = await workbuddy_validate_api_key(api_key)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    ch = await _upsert_workbuddy_channel(
        request,
        user,
        auth_source="api-key",
        api_key=api_key,
        models=models or None,
    )
    return {"ok": True, "method": "api-key", "channel": _public_channel(ch)}


# ---------------------------------------------------------------------------
# 我的豆包（豆包网页版 doubao.com 渠道：粘贴浏览器 Cookie 绑定）
# ---------------------------------------------------------------------------

DOUBAO_WEB_DEFAULT_MODELS = ["doubao-web", "doubao-web-think"]
DOUBAO_WEB_DEFAULT_MAPPING = {"doubao": "doubao-web", "doubao-think": "doubao-web-think"}


async def _upsert_doubao_channel(request: Request, user: User, cookie: str, ms_token: str = "") -> Channel:
    """把已验证的豆包网页版 Cookie 写入（新建或更新）归属该用户的 doubao-web 渠道。"""
    channel_config: dict[str, Any] = {
        "cookie": cookie,
        "base_url": "https://www.doubao.com",
        "models": DOUBAO_WEB_DEFAULT_MODELS,
        "timeout": 300,
    }
    if ms_token:
        channel_config["ms_token"] = ms_token
    db = request.app.state.db
    async with db.session() as s:
        ch = (
            await s.execute(
                select(Channel)
                .where(Channel.owner_user_id == user.id, Channel.type == "doubao-web")
                .order_by(Channel.id)
            )
        ).scalars().first()
        if ch is None:
            name = f"doubao-{user.username}"[:64]
            exists = (await s.execute(select(Channel).where(Channel.name == name))).scalar_one_or_none()
            if exists is not None:
                name = f"{name}-{secrets.token_hex(2)}"[:64]
            ch = Channel(
                name=name,
                type="doubao-web",
                owner_user_id=user.id,
                config=json.dumps(channel_config, ensure_ascii=False),
                models=json.dumps(DOUBAO_WEB_DEFAULT_MODELS, ensure_ascii=False),
                model_mapping=json.dumps(DOUBAO_WEB_DEFAULT_MAPPING, ensure_ascii=False),
                priority=10,
                weight=1,
                enabled=True,
                healthy=True,
            )
            s.add(ch)
        else:
            ch.config = json.dumps(channel_config, ensure_ascii=False)
            if not json.loads(ch.models or "[]"):
                ch.models = json.dumps(DOUBAO_WEB_DEFAULT_MODELS, ensure_ascii=False)
            if not (ch.model_mapping and json.loads(ch.model_mapping or "{}")):
                ch.model_mapping = json.dumps(DOUBAO_WEB_DEFAULT_MAPPING, ensure_ascii=False)
            ch.enabled = True
            ch.healthy = True
            ch.fail_count = 0
            ch.last_error = None
        await s.commit()
        await s.refresh(ch)
        return ch


@router.post("/me/doubao/bind")
async def doubao_bind(request: Request, body: dict, user: User = Depends(get_current_user)) -> dict:
    """绑定自己的豆包网页账号：粘贴浏览器 Cookie（必须含 sessionid），可另填 msToken。"""
    cookie = str(body.get("cookie") or "").strip()
    ms_token = str(body.get("ms_token") or "").strip()
    if not cookie:
        raise HTTPException(status_code=400, detail="请粘贴豆包网页版 Cookie（必须包含 sessionid）")
    # 允许只粘贴 sessionid 的值
    if "sessionid=" not in cookie:
        if cookie.startswith("sessionid") or len(cookie) < 20 or any(c in cookie for c in " ;=\n\r\t"):
            raise HTTPException(
                status_code=400,
                detail="Cookie 里没有找到 sessionid：请在 www.doubao.com 登录后 F12 → Network → 任意请求 → Request Headers 复制整段 Cookie",
            )
        cookie = f"sessionid={cookie}"
    ch = await _upsert_doubao_channel(request, user, cookie, ms_token)
    return {"ok": True, "method": "cookie", "channel": _public_channel(ch)}


_DB_BIND_TOKENS: dict[str, dict[str, Any]] = {}
DB_BIND_TOKEN_TTL = 300.0
_PUBLIC_BASE = os.environ.get("REVGATE_PUBLIC_URL") or "https://revgate.gatsbyzz.site"
_CORS_ANY = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


def _doubao_bind_script(token: str, base: str) -> str:
    """生成可在已登录 www.doubao.com 的 DevTools Console 里直接运行的绑定脚本。"""
    js = (
        "(async () => {\n"
        "  const API = " + json.dumps(base.rstrip('/')) + ";\n"
        "  const TOKEN = " + json.dumps(token) + ";\n"
        "  const read = () => { try { return document.cookie || ''; } catch (e) { return ''; } };\n"
        "  const hasSid = (c) => /(^|;\\s*)sessionid=/.test(c);\n"
        "  let cookie = read();\n"
        "  if (!hasSid(cookie)) {\n"
        "    cookie = prompt('当前页面 JS 读不到 sessionid（可能是 HttpOnly）。请在本页 F12 → Network → 点任意请求 → Request Headers 复制整段 Cookie 粘贴到下面：', '') || '';\n"
        "  }\n"
        "  if (!hasSid(cookie)) { console.error('没有拿到含 sessionid 的 Cookie，已取消'); return; }\n"
        "  try {\n"
        "    const res = await fetch(API + '/api/me/doubao/bind-cookie', {\n"
        "      method: 'POST', headers: { 'Content-Type': 'text/plain' },\n"
        "      body: JSON.stringify({ token: TOKEN, cookie })\n"
        "    });\n"
        "    const d = await res.json().catch(() => ({}));\n"
        "    if (res.ok && d.ok) { console.log('RevGate 豆包绑定成功'); alert('RevGate 豆包绑定成功！可以关闭这个控制台，回到 RevGate 页面查看。'); }\n"
        "    else { console.error('绑定失败', d); alert('绑定失败：' + (d.detail || JSON.stringify(d))); }\n"
        "  } catch (e) { console.error(e); alert('绑定请求失败：' + e); }\n"
        "})();"
    )
    return js


@router.post("/me/doubao/bind-token")
async def doubao_bind_token(request: Request, user: User = Depends(get_current_user)) -> dict:
    """生成一次性「浏览器一键发送 Cookie」令牌，并返回可直接粘进豆包网页 DevTools 的脚本。"""
    now = time.monotonic()
    for k, v in list(_DB_BIND_TOKENS.items()):
        if now - float(v.get("created", 0)) > DB_BIND_TOKEN_TTL:
            _DB_BIND_TOKENS.pop(k, None)
    token = secrets.token_urlsafe(24)
    _DB_BIND_TOKENS[token] = {"user_id": user.id, "created": now, "done": False}
    base = os.environ.get("REVGATE_PUBLIC_URL") or "https://revgate.gatsbyzz.site"
    return {"token": token, "expires_in": int(DB_BIND_TOKEN_TTL), "script": _doubao_bind_script(token, base)}


@router.get("/me/doubao/bind-token/{token}")
async def doubao_bind_token_status(token: str, user: User = Depends(get_current_user)) -> dict:
    ent = _DB_BIND_TOKENS.get(token)
    if ent is None or ent.get("user_id") != user.id:
        return {"status": "pending"}
    if ent.get("done"):
        return {"status": "done"}
    if time.monotonic() - float(ent.get("created", 0)) > DB_BIND_TOKEN_TTL:
        _DB_BIND_TOKENS.pop(token, None)
        return {"status": "expired"}
    return {"status": "pending"}


async def _bind_cookie_with_token(request: Request, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    token = str(data.get("token") or "").strip()
    cookie = str(data.get("cookie") or "").strip()
    ms_token = str(data.get("ms_token") or "").strip()
    ent = _DB_BIND_TOKENS.get(token)
    if ent is None or ent.get("done"):
        return 400, {"detail": "绑定令牌无效或已使用，请回到 RevGate 控制台重新生成脚本"}
    if time.monotonic() - float(ent.get("created", 0)) > DB_BIND_TOKEN_TTL:
        _DB_BIND_TOKENS.pop(token, None)
        return 400, {"detail": "绑定令牌已过期（5 分钟有效），请回到 RevGate 控制台重新生成脚本"}
    if not cookie:
        return 400, {"detail": "脚本没有拿到 Cookie（页面可能未登录或缺少 sessionid）"}
    if "sessionid=" not in cookie:
        return 400, {"detail": "Cookie 里没有 sessionid，请在已登录的 www.doubao.com 页面运行脚本"}
    db = request.app.state.db
    async with db.session() as s:
        user = await s.get(User, int(ent["user_id"]))
    if user is None:
        return 400, {"detail": "用户不存在"}
    ch = await _upsert_doubao_channel(request, user, cookie, ms_token)
    ent["done"] = True
    ch_pub = _public_channel(ch)
    return 200, {"ok": True, "method": "bind-token", "channel": ch_pub}


@router.api_route("/me/doubao/bind-cookie", methods=["POST", "OPTIONS"])
async def doubao_bind_cookie(request: Request):
    """跨源（www.doubao.com 页面脚本）回传 Cookie：用一次性 token 鉴权，不走登录态，故意用 text/plain 避免预检。"""
    from fastapi.responses import JSONResponse

    if request.method == "OPTIONS":
        return Response(status_code=204, headers=_CORS_ANY)
    raw = await request.body()
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    status, body = await _bind_cookie_with_token(request, data)
    return JSONResponse(status_code=status, content=body, headers=_CORS_ANY)


_DB_QR_SESSIONS: dict[str, dict[str, Any]] = {}
DB_QR_TTL = 180.0


async def _db_qr_cleanup_user(user_id: int) -> None:
    for sid, sess in list(_DB_QR_SESSIONS.items()):
        if sess.get("user_id") == user_id:
            _DB_QR_SESSIONS.pop(sid, None)
            await dbb.close_engine(sess.get("engine"))


@router.post("/me/doubao/qr/start")
async def doubao_qr_start(request: Request, user: User = Depends(get_current_user)) -> dict:
    """一键获取：服务端无头浏览器打开豆包登录弹层，截图二维码给前端展示。"""
    await _db_qr_cleanup_user(user.id)
    try:
        engine = await dbb.launch_login()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"启动无头浏览器失败: {e}") from e
    sid = secrets.token_urlsafe(18)
    _DB_QR_SESSIONS[sid] = {"id": sid, "user_id": user.id, "created": time.monotonic(), "engine": engine}
    qr = await dbb.capture_qr(engine)
    return {"session_id": sid, "qr": qr, "expires_in": int(DB_QR_TTL)}


@router.get("/me/doubao/qr/{session_id}")
async def doubao_qr_poll(request: Request, session_id: str, user: User = Depends(get_current_user)) -> dict:
    sess = _DB_QR_SESSIONS.get(session_id)
    if sess is None or sess.get("user_id") != user.id:
        raise HTTPException(status_code=404, detail="二维码会话不存在或已结束，请重新获取")
    if time.monotonic() - sess["created"] > DB_QR_TTL:
        _DB_QR_SESSIONS.pop(session_id, None)
        await dbb.close_engine(sess.get("engine"))
        return {"status": "expired"}
    engine = sess["engine"]
    cookie = await dbb.read_cookie_header(engine)
    if cookie:
        _DB_QR_SESSIONS.pop(session_id, None)
        # 扫码完成后浏览器之前有自动弹出的下载/引导，直接关掉
        await dbb.close_engine(engine)
        ch = await _upsert_doubao_channel(request, user, cookie)
        return {"status": "done", "channel": _public_channel(ch)}
    qr = await dbb.capture_qr(engine)
    return {"status": "pending", "qr": qr}


@router.delete("/me/doubao/qr/{session_id}")
async def doubao_qr_cancel(request: Request, session_id: str, user: User = Depends(get_current_user)) -> dict:
    sess = _DB_QR_SESSIONS.pop(session_id, None)
    if sess is not None and sess.get("user_id") == user.id:
        await dbb.close_engine(sess.get("engine"))
    return {"ok": True}


@router.post("/me/channels/{channel_id}/test")
async def test_my_channel(request: Request, channel_id: int, user: User = Depends(get_current_user)) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        ch = await s.get(Channel, channel_id)
        if ch is None or ch.owner_user_id != user.id:
            raise HTTPException(status_code=404, detail="渠道不存在")
    ok, message = await request.app.state.watchdog.check_channel(channel_id)
    return {"ok": ok, "message": message}


# ---------------------------------------------------------------------------
# 我的日志 / 用量（只看自己的 Key）
# ---------------------------------------------------------------------------


async def _my_key_ids(request: Request, user: User) -> list[int]:
    db = request.app.state.db
    async with db.session() as s:
        rows = (await s.execute(select(ApiKey.id).where(ApiKey.user_id == user.id))).scalars().all()
    return list(rows)


@router.get("/me/logs")
async def my_logs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(get_current_user),
) -> dict:
    ids = await _my_key_ids(request, user)
    if not ids:
        return {"items": []}
    db = request.app.state.db
    async with db.session() as s:
        rows = (
            await s.execute(
                select(RequestLog).where(RequestLog.key_id.in_(ids)).order_by(RequestLog.id.desc()).limit(limit)
            )
        ).scalars().all()
    return {
        "items": [
            {
                "id": r.id,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "key_name": r.key_name,
                "channel_name": r.channel_name,
                "model": r.model,
                "stream": r.stream,
                "status": r.status,
                "latency_ms": r.latency_ms,
                "total_tokens": r.total_tokens,
                "error": r.error,
            }
            for r in rows
        ]
    }


@router.get("/me/usage")
async def my_usage(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    user: User = Depends(get_current_user),
) -> dict:
    ids = await _my_key_ids(request, user)
    since = utcnow() - timedelta(days=days)
    empty = {"days": [], "by_key": [], "totals": {"requests": 0, "errors": 0, "tokens": 0}}
    if not ids:
        return empty
    db = request.app.state.db
    async with db.session() as s:
        day_rows = (
            await s.execute(
                select(
                    func.date(RequestLog.created_at).label("day"),
                    func.count(RequestLog.id).label("requests"),
                    func.sum(case((RequestLog.status == "error", 1), else_=0)).label("errors"),
                    func.sum(RequestLog.total_tokens).label("total_tokens"),
                )
                .where(RequestLog.key_id.in_(ids), RequestLog.created_at >= since)
                .group_by(func.date(RequestLog.created_at))
                .order_by(func.date(RequestLog.created_at))
            )
        ).all()
        by_key = (
            await s.execute(
                select(
                    RequestLog.key_name,
                    func.count(RequestLog.id).label("requests"),
                    func.sum(RequestLog.total_tokens).label("total_tokens"),
                )
                .where(RequestLog.key_id.in_(ids), RequestLog.created_at >= since)
                .group_by(RequestLog.key_name)
                .order_by(func.sum(RequestLog.total_tokens).desc())
            )
        ).all()
        tot = (
            await s.execute(
                select(
                    func.count(RequestLog.id),
                    func.sum(case((RequestLog.status == "error", 1), else_=0)),
                    func.sum(RequestLog.total_tokens),
                ).where(RequestLog.key_id.in_(ids))
            )
        ).one()
    return {
        "days": [
            {
                "date": str(r.day),
                "requests": int(r.requests or 0),
                "errors": int(r.errors or 0),
                "total_tokens": int(r.total_tokens or 0),
            }
            for r in day_rows
        ],
        "by_key": [
            {"key_name": r.key_name, "requests": int(r.requests or 0), "total_tokens": int(r.total_tokens or 0)}
            for r in by_key
        ],
        "totals": {
            "requests": int(tot[0] or 0),
            "errors": int(tot[1] or 0),
            "tokens": int(tot[2] or 0),
        },
    }