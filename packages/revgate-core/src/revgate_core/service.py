"""网关核心服务：鉴权与限流/配额、渠道实例化、带失败切换的转发、写日志与用量统计。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, Awaitable, Callable

from sqlalchemy import select, update

from .adapter import Adapter, AdapterError, ChatRequest, Delta, get_adapter_class
from .balancer import (
    Balancer,
    channel_accepts_model,
    channel_model_names,
    resolve_upstream_model,
)
from .config import AppConfig
from .db import Database
from .models import ApiKey, Channel, RequestLog, utcnow
from .security import hash_key
from .toolcall import build_emulated_request, emulate_tool_calls

log = logging.getLogger("revgate.service")

# 这些错误是「请求内容本身有问题」，不应计入渠道失败次数
_CLIENT_SIDE_HINTS = (
    "input_exceeds_limit",
    "内容超长",
    "context length",
    "too many tokens",
    "maximum context",
    "prompt is too long",
)


# 「渠道账号掉登录」类错误：展示时翻译成可操作指引
_AUTH_HINT_WORDS = ("invalid_token", "authorization failed", "authorization required", "please log in again", "token 失效", "登录已过期")


def is_token_expired_error(message: str) -> bool:
    low = (message or "").lower()
    return any(h in low for h in _AUTH_HINT_WORDS)


def is_client_side_error(message: str) -> bool:
    low = (message or "").lower()
    return any(h.lower() in low for h in _CLIENT_SIDE_HINTS)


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
        # 适配器实例缓存：channel_id -> (type, config_json, 实例)。
        # 会话型适配器（如 deepseek-web）需要跨请求保留会话状态，所以不能每个请求都新建实例；
        # 渠道类型或配置变化时自动重建。热重载适配器后调用 reset_adapters() 清空。
        self._adapters: dict[int, tuple[str, str, Adapter]] = {}
        # 渠道 userToken 过期时的续期回调（由 server 注入：channel_id -> (是否续期成功, 说明)）。
        # core 不直接依赖 DeepSeek 登录接口，保持可插拔；None 表示不做自动续期。
        self.token_refresher: Callable[[int], Awaitable[tuple[bool, str]]] | None = None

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
    def _merged_config(self, channel: Channel) -> dict[str, Any]:
        cfg: dict[str, Any] = self.config.adapter_defaults(channel.type)
        try:
            own = json.loads(channel.config or "{}")
        except ValueError:
            own = {}
        if isinstance(own, dict):
            cfg.update(own)
        return cfg

    def build_adapter(self, channel: Channel) -> Adapter:
        """新建一个适配器实例（不缓存；看门狗/管理台测试用）。"""
        cls = get_adapter_class(channel.type)
        return cls(self._merged_config(channel))

    def get_adapter(self, channel: Channel) -> Adapter:
        """取渠道对应的长期存活适配器实例（按 type+config 缓存，配置变化自动重建）。"""
        key = (channel.type, channel.config or "{}")
        cached = self._adapters.get(channel.id)
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
        adapter = self.build_adapter(channel)
        self._adapters[channel.id] = (key[0], key[1], adapter)
        return adapter

    def reset_adapters(self) -> None:
        """清空适配器缓存（热重载适配器模块后调用，旧类实例一并释放）。"""
        self._adapters.clear()

    @staticmethod
    def _emulation_enabled(adapter: Adapter) -> bool:
        """适配器没原生 tools 协议时，是否允许用提示词模拟兜底（渠道可用 tool_emulation: false 关闭）。"""
        try:
            if not adapter.emulated_function_call():
                return False
        except Exception:  # noqa: BLE001
            return False
        flag = (adapter.config or {}).get("tool_emulation")
        return flag is not False

    def _channel_supports_request(self, channel: Channel, needs_functions: bool) -> bool:
        """能力声明硬过滤：带 tools 的请求走「原生支持 function call」或「可模拟工具调用」的渠道。"""
        try:
            adapter = self.get_adapter(channel)
        except KeyError:
            return False
        try:
            if adapter.supported_path() != "/v1/chat/completions":
                return False
            if needs_functions and not adapter.function_call_supported() and not self._emulation_enabled(adapter):
                return False
        except Exception:  # noqa: BLE001 —— 能力声明异常按不支持处理
            return False
        return True

    # ---------------- 多用户隔离 ----------------
    @staticmethod
    def _channel_allowed(channel: Channel, key: ApiKey | None) -> bool:
        """渠道可见性：系统共享渠道（owner 为空）所有人可用；
        用户自有渠道（owner 非空）只有属主自己的 Key 可用；
        管理员创建的全局限额 Key（key.user_id 为空）不受限，可访问全部渠道。
        """
        owner = getattr(channel, "owner_user_id", None)
        if owner is None:
            return True
        if key is None:
            return False
        key_owner = getattr(key, "user_id", None)
        if key_owner is None:
            return True
        return owner == key_owner

    # ---------------- 模型列表 ----------------
    async def list_models(self, key: ApiKey | None = None) -> list[str]:
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712
        models: set[str] = set()
        for c in channels:
            if c.healthy and self._channel_allowed(c, key):
                models.update(channel_model_names(c))
        return sorted(models)

    async def ensure_model_available(self, model: str, key: ApiKey | None = None) -> None:
        """在开始流式响应前先确认存在可用渠道，避免 200 之后才发现无渠道。"""
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712
        if not any(
            c.healthy and self._channel_allowed(c, key) and channel_accepts_model(c, model)
            for c in channels
        ):
            raise NoChannelError(f"没有可用渠道支持模型 {model}{self._unhealthy_hint(channels, model, key)}")

    @staticmethod
    def _unhealthy_hint(channels: list[Channel], model: str, key: ApiKey | None) -> str:
        """没有可用渠道时，把「本来是支持的渠道为什么不能用」的原因带出来，方便直接修。"""
        notes: list[str] = []
        for c in channels:
            if not channel_accepts_model(c, model):
                continue
            if c.healthy:
                continue
            reason = (c.last_error or "").strip().replace("\n", " ")
            if len(reason) > 160:
                reason = reason[:160] + "…"
            if is_token_expired_error(reason):
                reason = "账号已在 DeepSeek 侧登出（token 失效），请到「我的 DeepSeek」重新扫码登录"
            notes.append(f"{c.name}：{reason or '不健康（原因未记录）'}")
        if not notes:
            return ""
        return "（已匹配到但当前不可用的渠道：" + "；".join(notes[:3]) + "。修好后可在管理台点「测试/启用」恢复）"

    # ---------------- 转发 ----------------
    def _debug_dump_request(self, req: ChatRequest, effective_req: ChatRequest, emulate: bool) -> None:
        """临时排查用：REVGATE_DEBUG_CAPTURE=1 时把每条请求的原始消息/工具/模拟后的消息落盘到 data/debug_req。"""
        from pathlib import Path

        d = Path("/app/data/debug_req")
        d.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        tools = []
        for t in (req.extra or {}).get("tools") or []:
            fn = t.get("function") if isinstance(t, dict) and isinstance(t.get("function"), dict) else t
            if isinstance(fn, dict):
                tools.append(fn.get("name"))
        rec = {
            "ts": ts,
            "model": req.model,
            "emulate": emulate,
            "extra_keys": sorted((req.extra or {}).keys()),
            "tool_names": tools,
            "messages": req.messages,
            "effective_messages": effective_req.messages,
        }
        (d / f"{ts}_req.json").write_text(json.dumps(rec, ensure_ascii=False, default=str), encoding="utf-8")

    async def chat_stream(self, key: ApiKey, req: ChatRequest) -> AsyncIterator[Delta]:
        """带失败切换的转发。

        - 首个 Delta 之前的失败（含首 token 超时）会自动切到下一个候选渠道；
        - 一旦已经向客户端吐过数据，中途失败无法切换，只能记错误并中断；
        - 渠道设置 max_concurrency 时，并发已满的候选会被跳过；全部候选都满则抛 ServiceBusyError。
        """
        async with self.db.session() as s:
            channels = (await s.execute(select(Channel).where(Channel.enabled == True))).scalars().all()  # noqa: E712
        # 多用户隔离：只在该 Key 可见的渠道里选（系统共享渠道 + 属主自己的渠道）
        channels = [c for c in channels if self._channel_allowed(c, key)]

        # 带 tools/functions 的请求要求渠道适配器声明 function_call_supported=True
        needs_functions = bool(req.extra.get("tools") or req.extra.get("functions"))
        strategy = getattr(self.config.gateway, "balance_strategy", "balanced")
        all_candidates = self.balancer.candidates(
            channels, req.model, strategy=strategy, inflight=self._inflight
        )
        all_candidates = [c for c in all_candidates if self._channel_supports_request(c, needs_functions)]
        if not all_candidates:
            if needs_functions:
                raise NoChannelError(
                    f"没有可用渠道支持模型 {req.model} 的工具调用：该请求带了 tools，"
                    "但所有候选渠道既没有原生 function call，也没有开启工具调用模拟。"
                    "可换个支持 tools 的模型，或在渠道配置里设置 tool_emulation: true"
                )
            raise NoChannelError(f"没有可用渠道支持模型 {req.model}{self._unhealthy_hint(channels, req.model, key)}")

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
            # 每个渠道最多尝试两次：第二次只在「userToken 过期且自动续期成功」时发生
            for attempt in (0, 1):
                started = time.perf_counter()
                self._inflight[channel.id] = self._inflight.get(channel.id, 0) + 1
                self.balancer.mark_used(channel.id)
                got_first = False
                usage: dict[str, Any] | None = None
                agen = None
                try:
                    adapter = self.get_adapter(channel)
                    # model_mapping：客户端模型名 → 上游模型名（日志里仍记客户端原始模型名）
                    upstream_model = resolve_upstream_model(channel, req.model)
                    effective_req = req if upstream_model == req.model else replace(req, model=upstream_model)
                    emulate = needs_functions and not adapter.function_call_supported()
                    if emulate:
                        # 上游没有 tools 协议：把 tools 编译成系统提示，回复里的 <tool_call> 再解析回标准 tool_calls
                        compact = (adapter.config or {}).get("tool_instructions") != "full"
                        effective_req = build_emulated_request(effective_req, compact=compact)
                    if os.environ.get("REVGATE_DEBUG_CAPTURE"):
                        try:
                            self._debug_dump_request(req, effective_req, emulate)
                        except Exception:  # noqa: BLE001
                            pass
                    agen = adapter.chat(effective_req).__aiter__()
                    if emulate:
                        agen = emulate_tool_calls(agen).__aiter__()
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
                        # 对外响应里的 model 回填成客户端请求的模型名（与日志口径一致）
                        if delta.model == upstream_model and upstream_model != req.model:
                            delta = replace(delta, model=req.model)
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
                    # userToken 过期（渠道账号被登出）：先用保存的账密自动续期，成功后同渠道重试一次
                    if (
                        attempt == 0
                        and not got_first
                        and self.token_refresher is not None
                        and is_token_expired_error(msg)
                    ):
                        refreshed, info = False, ""
                        try:
                            refreshed, info = await self.token_refresher(channel.id)
                        except Exception as re_err:  # noqa: BLE001
                            log.warning("channel %s 自动续期异常: %s", channel.name, re_err)
                        if refreshed:
                            fresh = await self._reload_channel(channel.id)
                            if fresh is not None:
                                log.info("channel %s userToken 已自动续期，重试本次请求", channel.name)
                                await self._write_log(
                                    key, channel, req, "error", started, f"{msg}（已自动续期，重试）", usage
                                )
                                channel = fresh
                                continue  # 进下一轮 attempt（finally 照常收尾）
                    # 请求本身太长属于客户端问题，不能算渠道故障（否则会把健康渠道摘掉）
                    if not is_client_side_error(msg):
                        await self._mark_failure(channel.id, msg)
                    await self._write_log(key, channel, req, "error", started, msg, usage)
                    if got_first:
                        # 已经吐过内容，无法无感切渠道，直接抛给上层终止
                        raise UpstreamError(f"渠道 {channel.name} 流式中途失败: {msg}") from e
                    break  # 换下一个候选渠道
                finally:
                    if agen is not None and hasattr(agen, "aclose"):
                        try:
                            await agen.aclose()
                        except Exception:  # noqa: BLE001
                            pass
                    self._inflight[channel.id] = max(0, self._inflight.get(channel.id, 1) - 1)

        raise UpstreamError(f"所有候选渠道均失败: {last_err}") from last_err

    # ---------------- 状态回写 ----------------
    async def _reload_channel(self, channel_id: int) -> Channel | None:
        """重读渠道（续期改了 config 后需要拿到新 token 重建适配器）。"""
        async with self.db.session() as s:
            return await s.get(Channel, channel_id)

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