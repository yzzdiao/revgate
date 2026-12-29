"""网关核心服务：鉴权与限流/配额、渠道实例化、带失败切换的转发、写日志与用量统计。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict, deque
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


class QuotaExceededError(Exception):
    """Key 的 tokens 配额已用完。"""


class RateLimitError(Exception):
    """Key 触发了每分钟请求数上限。"""


class NoChannelError(Exception):
    """没有可用渠道能接这个模型。"""


class ServiceBusyError(Exception):
    """有渠道能接，但所有候选渠道的并发上限都满了。"""


class UpstreamError(Exception):
    """所有候选渠道都失败，或流式中途断掉。"""


class GatewayService:
    def __init__(self, db: Database, config: AppConfig):
        self.db = db
        self.config = config
        self.balancer = Balancer()
        # 渠道并发计数：channel_id -> 正在处理中的请求数（单进程 asyncio 事件循环内读写，无需加锁）
        self._inflight: dict[int, int] = {}
        # RPM 滑动窗口：key_id -> 最近 60 秒内的请求时间戳
        self._rpm_windows: dict[int, deque[float]] = defaultdict(deque)

    # ---------------- 鉴权 / 限额 ----------------
    async def authenticate(self, raw_key: str) -> ApiKey:
        if not raw_key:
            raise AuthError("missing api key")
        h = hash_key(raw_key)
        async with self.db.session() as s:
            key = (await s.execute(select(ApiKey).where(ApiKey.key_hash == h))).scalar_one_or_none()
        if key is None or not key.enabled:
            raise AuthError("invalid api key")
        return key

    def check_key_limits(self, key: ApiKey) -> None:
        """请求前检查配额与 RPM。注意：要在查缓存之前调用，避免超限 Key 蹭到缓存结果。"""
        if key.quota_tokens and key.used_tokens >= key.quota_tokens:
            raise QuotaExceededError(
                f"key 额度已用完（已用 {key.used_tokens} / 上限 {key.quota_tokens} tokens）"
            )
        if key.rpm_limit and key.rpm_limit > 0:
            now = time.time()
            dq = self._rpm_windows[key.id]
            while dq and now - dq[0] >= 60.0:
                dq.popleft()
            if len(dq) >= key.rpm_limit:
                raise RateLimitError(f"超过速率限制：每分钟最多 {key.rpm_limit} 次请求")
            dq.append(now)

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
            if c.healthy:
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
        """带失败切换的转发。

        - 首个 Delta 之前的失败（含首 token 超时）会自动切到下一个候选渠道；
        - 一旦已经向客户端吐过数据，中途失败无法切换，只能记错误并中断；
        - 渠道设置 max_concurrency 时，并发已满的候选会被跳过；全部候选都满则抛 ServiceBusyError。
        """
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712

        all_candidates = self.balancer.candidates(channels, req.model)
        if not all_candidates:
            raise NoChannelError(f"没有可用渠道支持模型 {req.model}")

        candidates = []
        for ch in all_candidates:
            cap = int(getattr(ch, "max_concurrency", 0) or 0)
            if cap > 0 and self._inflight.get(ch.id, 0) >= cap:
                continue  # 该渠道并发已满，跳到下一个候选
            candidates.append(ch)
        if not candidates:
            raise ServiceBusyError(f"模型 {req.model} 的所有候选渠道并发均已满，请稍后重试")

        first_timeout = float(getattr(self.config.gateway, "first_token_timeout", 0) or 0)
        last_err: Exception | None = None

        for channel in candidates:
            started = time.perf_counter()
            self._inflight[channel.id] = self._inflight.get(channel.id, 0) + 1
            got_first = False
            usage: dict[str, Any] | None = None
            agen = None
            try:
                adapter = self.build_adapter(channel)
                agen = adapter.chat(req).__aiter__()
                while True:
                    try:
                        if not got_first and first_timeout > 0:
                            delta = await asyncio.wait_for(agen.__anext__(), timeout=first_timeout)
                        else:
                            delta = await agen.__anext__()
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as te:
                        raise AdapterError(f"首 token 超时（{first_timeout}s 内无任何输出）") from te
                    if delta.usage:
                        usage = delta.usage
                    if not got_first:
                        got_first = True
                        await self._mark_success(channel.id)
                    yield delta
                # 正常结束（即使一个 Delta 都没有也算成功）
                if not got_first:
                    await self._mark_success(channel.id)
                await self._write_log(key, channel, req, "ok", started, None, usage)
                return
            except Exception as e:  # noqa: BLE001 —— 任何适配器异常都按渠道失败处理
                last_err = e
                msg = str(e) or e.__class__.__name__
                log.warning("channel %s(%s) failed: %s", channel.name, channel.type, msg)
                await self._mark_failure(channel.id, msg)
                await self._write_log(key, channel, req, "error", started, msg, usage)
                if got_first:
                    # 已经吐过内容，无法无感切渠道，直接抛给上层终止
                    raise UpstreamError(f"渠道 {channel.name} 流式中途失败: {msg}") from e
                continue
            finally:
                if agen is not None and hasattr(agen, "aclose"):
                    try:
                        await agen.aclose()
                    except Exception:  # noqa: BLE001
                        pass
                self._inflight[channel.id] = max(0, self._inflight.get(channel.id, 1) - 1)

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
        usage: dict[str, Any] | None = None,
    ) -> None:
        latency = int((time.perf_counter() - started) * 1000)
        prompt_t = int((usage or {}).get("prompt_tokens") or 0)
        completion_t = int((usage or {}).get("completion_tokens") or 0)
        total_t = int((usage or {}).get("total_tokens") or (prompt_t + completion_t))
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
                    prompt_tokens=prompt_t,
                    completion_tokens=completion_t,
                    total_tokens=total_t,
                    error=(error[:2000] if error else None),
                )
            )
            values: dict[str, Any] = {
                "request_count": ApiKey.request_count + 1,
                "last_used_at": utcnow(),
            }
            if status == "ok" and total_t > 0:
                values["used_tokens"] = ApiKey.used_tokens + total_t
            await s.execute(update(ApiKey).where(ApiKey.id == key.id).values(**values))
            await s.commit()