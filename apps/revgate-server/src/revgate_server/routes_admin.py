"""管理 API：/admin/api/*，用 X-Admin-Token（或 Authorization: Bearer）鉴权。"""
from __future__ import annotations

import json
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import case, func, select

from revgate_core import (
    ApiKey,
    Channel,
    RequestLog,
    User,
    UserSession,
    hash_key,
    hash_password,
    adapter_info,
    get_adapter_class,
    hash_key,
    list_adapters,
    mask_key,
    new_api_key,
    reload_adapters,
    safe_equals,
)
from revgate_core.models import utcnow

from .schemas import ChannelCreate, ChannelUpdate, KeyCreate, KeyUpdate

router = APIRouter(prefix="/admin/api")


async def require_admin(request: Request) -> None:
    """管理员鉴权：支持 ① admin.token（X-Admin-Token / Bearer）② 控制台会话（Cookie）且账号 role=admin。"""
    cfg = request.app.state.config
    token = request.headers.get("X-Admin-Token") or ""
    if not token:
        auth = request.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    if token and safe_equals(token, cfg.admin.token):
        return
    # 回退：管理员账号的登录会话
    raw = request.cookies.get("revgate_session") or ""
    if raw:
        from datetime import timezone

        db = request.app.state.db
        async with db.session() as s:
            sess = (
                await s.execute(select(UserSession).where(UserSession.token_hash == hash_key(raw)))
            ).scalar_one_or_none()
            if sess is not None:
                exp = sess.expires_at if sess.expires_at.tzinfo else sess.expires_at.replace(tzinfo=timezone.utc)
                if exp >= utcnow():
                    user = await s.get(User, sess.user_id)
                    if user is not None and user.enabled and user.role == "admin":
                        return
    raise HTTPException(status_code=401, detail="invalid admin token")


def _iso(dt):
    return dt.isoformat() if dt else None


def _mask_channel_config(cfg: dict) -> dict:
    """渠道配置对外展示时去掉敏感项：登录密码密文只留「是否已保存」。"""
    cfg = dict(cfg)
    if "login_password" in cfg:
        cfg["login_password"] = "***"
    return cfg


def channel_out(c: Channel) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "type": c.type,
        "config": _mask_channel_config(json.loads(c.config or "{}")),
        "models": json.loads(c.models or "[]"),
        "model_mapping": json.loads(c.model_mapping or "{}"),
        "enabled": c.enabled,
        "healthy": c.healthy,
        "priority": c.priority,
        "weight": c.weight,
        "max_concurrency": c.max_concurrency,
        "fail_count": c.fail_count,
        "last_test_at": _iso(c.last_test_at),
        "last_error": c.last_error,
        "owner_user_id": getattr(c, "owner_user_id", None),
        "created_at": _iso(c.created_at),
    }


def key_out(k: ApiKey) -> dict:
    return {
        "id": k.id,
        "name": k.name,
        "user_id": getattr(k, "user_id", None),
        "key_preview": k.key_preview,
        "key": k.key_plain or "",
        "enabled": k.enabled,
        "request_count": k.request_count,
        "quota_tokens": k.quota_tokens,
        "used_tokens": k.used_tokens,
        "rpm_limit": k.rpm_limit,
        "last_used_at": _iso(k.last_used_at),
        "created_at": _iso(k.created_at),
    }


# ---------------------------------------------------------------- 鉴权检查
@router.post("/auth/check", dependencies=[Depends(require_admin)])
async def auth_check() -> dict:
    return {"ok": True}


# ---------------------------------------------------------------- 适配器
@router.get("/adapters", dependencies=[Depends(require_admin)])
async def adapters() -> dict:
    return {"items": list_adapters()}


@router.get("/adapters/{type_name}", dependencies=[Depends(require_admin)])
async def adapter_detail(type_name: str) -> dict:
    """单个适配器的详情：配置模板、配置说明（config_comment）、能力声明。"""
    try:
        cls = get_adapter_class(type_name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return adapter_info(cls, type_name)


@router.post("/adapters/reload", dependencies=[Depends(require_admin)])
async def adapters_reload(request: Request) -> dict:
    """热重载所有已注册适配器模块（含 config.plugins），不重启进程。"""
    cfg = request.app.state.config
    try:
        types = reload_adapters(cfg.plugins)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    # 清掉渠道适配器实例缓存：下一个请求用重载后的新类新建实例（会话型适配器的内存会话也随之重置）
    request.app.state.service.reset_adapters()
    return {"ok": True, "adapters": types}


# ---------------------------------------------------------------- 渠道
@router.get("/channels", dependencies=[Depends(require_admin)])
async def list_channels(request: Request) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        rows = (await s.execute(select(Channel).order_by(Channel.priority, Channel.id))).scalars().all()
    return {"items": [channel_out(c) for c in rows]}


@router.post("/channels", dependencies=[Depends(require_admin)])
async def create_channel(request: Request, body: ChannelCreate) -> dict:
    try:
        cls = get_adapter_class(body.type)
    except KeyError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    models = body.models
    if models is None:
        # 未显式给模型列表时，按适配器默认值（含全局默认配置）推导
        cfg = request.app.state.config.adapter_defaults(body.type)
        cfg.update(body.config)
        models = cls(cfg).supported_models() or []

    db = request.app.state.db
    async with db.session() as s:
        exists = (await s.execute(select(Channel).where(Channel.name == body.name))).scalar_one_or_none()
        if exists is not None:
            raise HTTPException(status_code=400, detail=f"渠道名已存在: {body.name}")
        ch = Channel(
            name=body.name,
            type=body.type,
            config=json.dumps(body.config, ensure_ascii=False),
            models=json.dumps(models, ensure_ascii=False),
            model_mapping=json.dumps(body.model_mapping or {}, ensure_ascii=False),
            priority=body.priority,
            weight=body.weight,
            max_concurrency=body.max_concurrency,
            enabled=body.enabled,
            healthy=True,
            owner_user_id=body.owner_user_id,
        )
        s.add(ch)
        await s.commit()
        await s.refresh(ch)
        return channel_out(ch)


@router.patch("/channels/{channel_id}", dependencies=[Depends(require_admin)])
async def update_channel(request: Request, channel_id: int, body: ChannelUpdate) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        ch = await s.get(Channel, channel_id)
        if ch is None:
            raise HTTPException(status_code=404, detail="channel not found")
        if body.name is not None:
            ch.name = body.name
        if body.config is not None:
            ch.config = json.dumps(body.config, ensure_ascii=False)
            # 配置变了（比如换了新 token / 新 wasm 路径）视为人工修复：清掉摘除状态让调度器立刻重试
            ch.healthy = True
            ch.fail_count = 0
            ch.last_error = None
        if body.models is not None:
            ch.models = json.dumps(body.models, ensure_ascii=False)
        if body.model_mapping is not None:
            ch.model_mapping = json.dumps(body.model_mapping, ensure_ascii=False)
        if body.priority is not None:
            ch.priority = body.priority
        if body.weight is not None:
            ch.weight = body.weight
        if body.max_concurrency is not None:
            ch.max_concurrency = body.max_concurrency
        if body.owner_user_id is not None:
            ch.owner_user_id = body.owner_user_id or None
        if body.enabled is not None:
            ch.enabled = body.enabled
            if body.enabled:
                # 重新启用时把健康状态一起复位，允许管理员手动救回被自动摘除的渠道
                ch.healthy = True
                ch.fail_count = 0
                ch.last_error = None
        await s.commit()
        await s.refresh(ch)
        return channel_out(ch)


@router.delete("/channels/{channel_id}", dependencies=[Depends(require_admin)])
async def delete_channel(request: Request, channel_id: int) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        ch = await s.get(Channel, channel_id)
        if ch is None:
            raise HTTPException(status_code=404, detail="channel not found")
        await s.delete(ch)
        await s.commit()
    return {"ok": True}


@router.post("/channels/{channel_id}/test", dependencies=[Depends(require_admin)])
async def test_channel(request: Request, channel_id: int) -> dict:
    ok, message = await request.app.state.watchdog.check_channel(channel_id)
    return {"ok": ok, "message": message}


# ---------------------------------------------------------------- API Key
@router.get("/keys", dependencies=[Depends(require_admin)])
async def list_keys(request: Request) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        rows = (await s.execute(select(ApiKey).order_by(ApiKey.id.desc()))).scalars().all()
        users = {u.id: u.username for u in (await s.execute(select(User))).scalars().all()}
    items = []
    for k in rows:
        item = key_out(k)
        item["owner"] = users.get(k.user_id, "系统") if k.user_id else "系统"
        items.append(item)
    return {"items": items}


# ---------------------------------------------------------------- 用户（多用户管理）
@router.get("/users", dependencies=[Depends(require_admin)])
async def list_users(request: Request) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        users = (await s.execute(select(User).order_by(User.id))).scalars().all()
        key_counts = dict(
            (await s.execute(select(ApiKey.user_id, func.count(ApiKey.id)).group_by(ApiKey.user_id))).all()
        )
        chan_counts = dict(
            (await s.execute(select(Channel.owner_user_id, func.count(Channel.id)).group_by(Channel.owner_user_id))).all()
        )
    return {
        "items": [
            {
                "id": u.id,
                "username": u.username,
                "email": getattr(u, "email", None) or "",
                "role": u.role,
                "enabled": u.enabled,
                "created_at": _iso(u.created_at),
                "keys": int(key_counts.get(u.id, 0)),
                "channels": int(chan_counts.get(u.id, 0)),
            }
            for u in users
        ]
    }


@router.patch("/users/{user_id}", dependencies=[Depends(require_admin)])
async def update_user(request: Request, user_id: int, body: dict) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        u = await s.get(User, user_id)
        if u is None:
            raise HTTPException(status_code=404, detail="user not found")
        if "enabled" in body:
            u.enabled = bool(body["enabled"])
        if body.get("role") in ("admin", "user"):
            u.role = body["role"]
        new_password = body.get("password")
        password_changed = False
        if new_password:
            if len(str(new_password)) < 8:
                raise HTTPException(status_code=400, detail="密码至少 8 位")
            u.password_hash = hash_password(str(new_password))
            password_changed = True
        # 停用或重置密码时，踢掉该用户现有的所有登录会话
        if (not u.enabled) or password_changed:
            rows = (
                await s.execute(select(UserSession).where(UserSession.user_id == u.id))
            ).scalars().all()
            for r in rows:
                await s.delete(r)
        await s.commit()
        return {
            "ok": True,
            "id": u.id,
            "enabled": u.enabled,
            "role": u.role,
            "password_changed": password_changed,
        }


@router.delete("/users/{user_id}", dependencies=[Depends(require_admin)])
async def delete_user(request: Request, user_id: int) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        u = await s.get(User, user_id)
        if u is None:
            raise HTTPException(status_code=404, detail="user not found")
        rows = (
            await s.execute(select(UserSession).where(UserSession.user_id == user_id))
        ).scalars().all()
        for r in rows:
            await s.delete(r)
        await s.delete(u)
        await s.commit()
    return {"ok": True}


@router.post("/keys", dependencies=[Depends(require_admin)])
async def create_key(request: Request, body: KeyCreate) -> dict:
    raw = new_api_key()
    db = request.app.state.db
    async with db.session() as s:
        k = ApiKey(
            name=body.name,
            key_hash=hash_key(raw),
            key_preview=mask_key(raw),
            key_plain=raw,
            quota_tokens=body.quota_tokens,
            rpm_limit=body.rpm_limit,
        )
        s.add(k)
        await s.commit()
        await s.refresh(k)
        out = key_out(k)
    out["key"] = raw  # 只在创建时返回一次明文
    return out


@router.patch("/keys/{key_id}", dependencies=[Depends(require_admin)])
async def update_key(request: Request, key_id: int, body: KeyUpdate) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        k = await s.get(ApiKey, key_id)
        if k is None:
            raise HTTPException(status_code=404, detail="key not found")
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
        return key_out(k)


@router.post("/keys/{key_id}/rotate", dependencies=[Depends(require_admin)])
async def rotate_key_admin(request: Request, key_id: int) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        k = await s.get(ApiKey, key_id)
        if k is None:
            raise HTTPException(status_code=404, detail="key not found")
        raw = new_api_key()
        k.key_hash = hash_key(raw)
        k.key_preview = mask_key(raw)
        k.key_plain = raw
        await s.commit()
        await s.refresh(k)
        out = key_out(k)
    out["key"] = raw
    return out


@router.delete("/keys/{key_id}", dependencies=[Depends(require_admin)])
async def delete_key(request: Request, key_id: int) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        k = await s.get(ApiKey, key_id)
        if k is None:
            raise HTTPException(status_code=404, detail="key not found")
        await s.delete(k)
        await s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- 日志 & 统计
@router.get("/logs", dependencies=[Depends(require_admin)])
async def list_logs(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    db = request.app.state.db
    async with db.session() as s:
        rows = (
            await s.execute(
                select(RequestLog).order_by(RequestLog.id.desc()).limit(limit).offset(offset)
            )
        ).scalars().all()
        total = (await s.execute(select(func.count(RequestLog.id)))).scalar_one()
    items = [
        {
            "id": r.id,
            "created_at": _iso(r.created_at),
            "key_name": r.key_name,
            "channel_name": r.channel_name,
            "model": r.model,
            "stream": r.stream,
            "status": r.status,
            "latency_ms": r.latency_ms,
            "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens,
            "total_tokens": r.total_tokens,
            "error": r.error,
        }
        for r in rows
    ]
    return {"items": items, "total": total}


@router.get("/stats/usage", dependencies=[Depends(require_admin)])
async def usage_stats(request: Request, days: int = Query(default=7, ge=1, le=90)) -> dict:
    """近 N 天用量：按日、按 Key、按渠道聚合 tokens 与请求数。"""
    db = request.app.state.db
    since = utcnow() - timedelta(days=days)
    async with db.session() as s:
        day_rows = (
            await s.execute(
                select(
                    func.date(RequestLog.created_at).label("day"),
                    func.count(RequestLog.id).label("requests"),
                    func.sum(case((RequestLog.status == "error", 1), else_=0)).label("errors"),
                    func.sum(RequestLog.prompt_tokens).label("prompt_tokens"),
                    func.sum(RequestLog.completion_tokens).label("completion_tokens"),
                    func.sum(RequestLog.total_tokens).label("total_tokens"),
                )
                .where(RequestLog.created_at >= since)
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
                .where(RequestLog.created_at >= since)
                .group_by(RequestLog.key_name)
                .order_by(func.sum(RequestLog.total_tokens).desc())
                .limit(20)
            )
        ).all()
        by_channel = (
            await s.execute(
                select(
                    RequestLog.channel_name,
                    func.count(RequestLog.id).label("requests"),
                    func.sum(RequestLog.total_tokens).label("total_tokens"),
                )
                .where(RequestLog.created_at >= since)
                .group_by(RequestLog.channel_name)
                .order_by(func.sum(RequestLog.total_tokens).desc())
                .limit(20)
            )
        ).all()
    return {
        "days": [
            {
                "date": str(r.day),
                "requests": int(r.requests or 0),
                "errors": int(r.errors or 0),
                "prompt_tokens": int(r.prompt_tokens or 0),
                "completion_tokens": int(r.completion_tokens or 0),
                "total_tokens": int(r.total_tokens or 0),
            }
            for r in day_rows
        ],
        "by_key": [{"key_name": r.key_name, "requests": int(r.requests or 0), "total_tokens": int(r.total_tokens or 0)} for r in by_key],
        "by_channel": [{"channel_name": r.channel_name, "requests": int(r.requests or 0), "total_tokens": int(r.total_tokens or 0)} for r in by_channel],
    }


@router.get("/overview", dependencies=[Depends(require_admin)])
async def overview(request: Request) -> dict:
    db = request.app.state.db
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    async with db.session() as s:
        channels = (await s.execute(select(Channel))).scalars().all()
        key_count = (await s.execute(select(func.count(ApiKey.id)))).scalar_one()
        log_count = (await s.execute(select(func.count(RequestLog.id)))).scalar_one()
        err_count = (
            await s.execute(select(func.count(RequestLog.id)).where(RequestLog.status == "error"))
        ).scalar_one()
        tokens_total = (await s.execute(select(func.coalesce(func.sum(RequestLog.total_tokens), 0)))).scalar_one()
        tokens_today = (
            await s.execute(select(func.coalesce(func.sum(RequestLog.total_tokens), 0)).where(RequestLog.created_at >= today))
        ).scalar_one()
    return {
        "channels_total": len(channels),
        "channels_enabled": sum(1 for c in channels if c.enabled),
        "channels_healthy": sum(1 for c in channels if c.enabled and c.healthy),
        "keys_total": key_count,
        "requests_total": log_count,
        "requests_error": err_count,
        "tokens_total": int(tokens_total or 0),
        "tokens_today": int(tokens_today or 0),
    }