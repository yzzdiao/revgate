"""FastAPI 应用工厂。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from revgate_core import (
    AppConfig,
    Channel,
    Database,
    GatewayService,
    TTLCache,
    Watchdog,
    load_config,
    load_plugins,
)

from .routes_admin import router as admin_router
from .deepseek_auth import DeepSeekTokenRefresher, load_secret_key
from .workbuddy_auth import WorkBuddyTokenRefresher
from .routes_anthropic import router as anthropic_router
from .routes_openai import router as openai_router
from .routes_user import router as user_router

STATIC_DIR = Path(__file__).parent / "static"
log = logging.getLogger("revgate.app")


def create_app(
    config: AppConfig | None = None,
    config_path: str | None = None,
    start_watchdog: bool = True,
) -> FastAPI:
    cfg = config or load_config(config_path)

    # 先导入内置适配器，再导入用户插件（插件可覆盖/新增适配器类型）
    import revgate_adapters  # noqa: F401
    load_plugins(cfg.plugins)

    logging.basicConfig(level=getattr(logging, cfg.logging.level.upper(), logging.INFO))

    db = Database(cfg.database.url)
    service = GatewayService(db, cfg)
    watchdog = Watchdog(db, cfg, service)
    # DeepSeek userToken / WorkBuddy accessToken 失效时自动续期：请求失败重试 + 看门狗巡检两条路都会触发
    deepseek_refresher = DeepSeekTokenRefresher(db, load_secret_key(cfg), config=cfg)
    workbuddy_refresher = WorkBuddyTokenRefresher(db, config=cfg)

    async def _refresh_channel_token(channel_id: int) -> tuple[bool, str]:
        async with db.session() as s:
            ch = await s.get(Channel, channel_id)
        if ch is not None and ch.type == "workbuddy":
            return await workbuddy_refresher.refresh(channel_id)
        return await deepseek_refresher.refresh(channel_id)

    service.token_refresher = _refresh_channel_token
    watchdog.token_refresher = _refresh_channel_token
    cache = TTLCache(ttl=cfg.cache.ttl, max_items=cfg.cache.max_items) if cfg.cache.enabled else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.init()
        task: asyncio.Task | None = None
        if start_watchdog and cfg.watchdog.enabled:
            task = asyncio.create_task(watchdog.run_forever())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            await db.dispose()

    app = FastAPI(title="RevGate", version="0.8.11", lifespan=lifespan)
    app.state.config = cfg
    app.state.db = db
    app.state.service = service
    app.state.watchdog = watchdog
    app.state.deepseek_refresher = deepseek_refresher
    app.state.workbuddy_refresher = workbuddy_refresher
    app.state.cache = cache

    # 浏览器端直接调 API 的客户端（NextChat / Lobe 等）需要 CORS；来源列表来自 server.cors_origins
    if cfg.server.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.server.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(openai_router)
    app.include_router(anthropic_router)
    app.include_router(admin_router)
    app.include_router(user_router)


    @app.exception_handler(HTTPException)
    async def http_exc_handler(request: Request, exc: HTTPException):
        # 业务路由把协议错误体放在 detail 里（OpenAI: {"error": {...}} / Anthropic: {"type":"error","error":{...}}），这里原样输出
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail)
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.get("/", include_in_schema=False)
    async def root():
        return FileResponse(STATIC_DIR / "console.html", media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @app.get("/admin", include_in_schema=False)
    async def admin_page():
        return FileResponse(STATIC_DIR / "console.html", media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"ok": True}

    return app