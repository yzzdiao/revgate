"""网关核心服务：鉴权、渠道实例化、带失败切换的转发、写日志。"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select, update

from .adapter import Adapter, AdapterError, ChatRequest, Delta, get_adapter_class
from .balancer import Balancer, channel_model_list
from .config import AppConfig
from .db import Database
from .models import ApiKey, Channel, RequestLog, utcnow
from .security import hash_key

log = logging.getLogger("revgate.service")


class AuthError(Exception):
    """API Key 无效或已禁用。"""


class NoChannelError(Exception):
    """没有可用渠道能接这个模型。"""


class UpstreamError(Exception):
    """所有候选渠道都失败，或流式中途断掉。"""


class GatewayService:
    def __init__(self, db: Database, config: AppConfig):
        self.db = db
        self.config = config
        self.balancer = Balancer()

    # ---------------- 鉴权 ----------------
    async def authenticate(self, raw_key: str) -> ApiKey:
        if not raw_key:
            raise AuthError("missing api key")
        h = hash_key(raw_key)
        async with self.db.session() as s:
            key = (await s.execute(select(ApiKey).where(ApiKey.key_hash == h))).scalar_one_or_none()
        if key is None or not key.enabled:
            raise AuthError("invalid api key")
        return key

    # ---------------- 渠道实例化 ----------------
    def build_adapter(self, channel: Channel) -> Adapter:
        cls = get_adapter_class(channel.type)
        cfg: dict[str, Any] = self.config.adapter_defaults(channel.type)
        try:
            own = json.loads(channel.config or "{}")
        except ValueError:
            own = {}
        cfg.update(own)
        return cls(cfg)

    # ---------------- 模型列表 ----------------
    async def list_models(self) -> list[str]:
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712
        models: set[str] = set()
        for c in channels:
            if not c.healthy:
                continue
            models.update(channel_model_list(c))
        return sorted(models)

    async def ensure_model_available(self, model: str) -> None:
        """在开始流式响应前先确认存在可用渠道，避免 200 之后才发现无渠道。"""
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712
        if not any(c.healthy and model in channel_model_list(c) for c in channels):
            raise NoChannelError(f"没有可用渠道支持模型 {model}")

    # ---------------- 转发 ----------------
    async def chat_stream(self, key: ApiKey, req: ChatRequest) -> AsyncIterator[Delta]:
        """带失败切换的转发：首个 Delta 之前的失败会自动切到下一个候选渠道；
        一旦已经开始向客户端吐数据，中途失败无法切换，只能记错误并中断。"""
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712

        candidates = self.balancer.candidates(channels, req.model)
        if not candidates:
            raise NoChannelError(f"没有可用渠道支持模型 {req.model}")

        last_err: Exception | None = None
        for channel in candidates:
            started = time.perf_counter()
            adapter = self.build_adapter(channel)
            got_first = False
            try:
                async for delta in adapter.chat(req):
                    if not got_first:
                        got_first = True
                        await self._mark_success(channel.id)
                    yield delta
                # 正常结束（即使一个 Delta 都没有也算成功）
                if not got_first:
                    await self._mark_success(channel.id)
                await self._write_log(key, channel, req, "ok", started, None)
                return
            except Exception as e:  # noqa: BLE001 —— 任何适配器异常都按渠道失败处理
                last_err = e
                msg = str(e) or e.__class__.__name__
                log.warning("channel %s(%s) failed: %s", channel.name, channel.type, msg)
                await self._mark_failure(channel.id, msg)
                await self._write_log(key, channel, req, "error", started, msg)
                if got_first:
                    # 已经吐过内容，无法无感切渠道，直接抛给上层终止
                    raise UpstreamError(f"渠道 {channel.name} 流式中途失败: {msg}") from e
                continue

        raise UpstreamError(f"所有候选渠道均失败: {last_err}") from last_err

    # ---------------- 状态回写 ----------------
    async def _mark_success(self, channel_id: int) -> None:
        async with self.db.session() as s:
            await s.execute(
                update(Channel)
                .where(Channel.id == channel_id)
                .values(healthy=True, fail_count=0, last_error=None)
            )
            await s.commit()

    async def _mark_failure(self, channel_id: int, message: str) -> None:
        fail_limit = max(1, self.config.watchdog.fail_limit)
        async with self.db.session() as s:
            ch = await s.get(Channel, channel_id)
            if ch is None:
                return
            ch.fail_count = (ch.fail_count or 0) + 1
            ch.last_error = message[:2000]
            if ch.fail_count >= fail_limit:
                ch.healthy = False
            await s.commit()

    async def _write_log(
        self,
        key: ApiKey,
        channel: Channel,
        req: ChatRequest,
        status: str,
        started: float,
        error: str | None,
    ) -> None:
        latency = int((time.perf_counter() - started) * 1000)
        async with self.db.session() as s:
            s.add(
                RequestLog(
                    key_id=key.id,
                    key_name=key.name,
                    channel_id=channel.id,
                    channel_name=channel.name,
                    model=req.model,
                    stream=req.stream,
                    status=status,
                    latency_ms=latency,
                    error=(error[:2000] if error else None),
                )
            )
            await s.execute(
                update(ApiKey)
                .where(ApiKey.id == key.id)
                .values(
                    request_count=ApiKey.request_count + 1,
                    last_used_at=utcnow(),
                )
            )
            await s.commit()