"""Anthropic 兼容接口：/v1/messages（Claude Code / Cline 等客户端直连用）。

把 Anthropic Messages 协议翻译成内部 ChatRequest，复用同一套选渠道 / 失败切换 / 限流 / 缓存逻辑；
响应再翻译回 Anthropic 的 message / SSE 事件流。
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from revgate_core import (
    ApiKey,
    ChatRequest,
    NoChannelError,
    QuotaExceededError,
    RateLimitError,
    ServiceBusyError,
    UpstreamError,
    make_cache_key,
)

from .routes_openai import require_api_key

router = APIRouter(prefix="/v1")

_STOP_REASON = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "end_turn",
}


def anthropic_error(status: int, message: str, err_type: str = "invalid_request_error"):
    return HTTPException(status_code=status, detail={"type": "error", "error": {"type": err_type, "message": message}})


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    out.append(str(block.get("text", "")))
                elif block.get("type") == "image":
                    out.append("[image]")
            elif isinstance(block, str):
                out.append(block)
        return "\n".join(x for x in out if x)
    return str(content or "")


def anthropic_to_chat_request(body: dict[str, Any]) -> ChatRequest:
    messages: list[dict[str, Any]] = []
    system = body.get("system")
    if system:
        sys_text = system if isinstance(system, str) else _flatten_content(system)
        if sys_text:
            messages.append({"role": "system", "content": sys_text})
    for m in body.get("messages") or []:
        if isinstance(m, dict):
            messages.append({"role": m.get("role", "user"), "content": _flatten_content(m.get("content", ""))})

    extra: dict[str, Any] = {}
    if body.get("top_p") is not None:
        extra["top_p"] = body["top_p"]
    if body.get("stop_sequences"):
        extra["stop"] = body["stop_sequences"]
    return ChatRequest(
        model=body.get("model", ""),
        messages=messages,
        stream=bool(body.get("stream", False)),
        temperature=body.get("temperature"),
        max_tokens=body.get("max_tokens"),
        extra=extra,
    )


def _usage_from(usage: dict | None) -> tuple[int, int]:
    u = usage or {}
    return int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)


def _message_body(msg_id: str, model: str, content: str, finish_reason: str, usage: dict | None) -> dict:
    prompt_t, completion_t = _usage_from(usage)
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": content}],
        "stop_reason": _STOP_REASON.get(finish_reason, "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": prompt_t, "output_tokens": completion_t},
    }


def _ev(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/messages")
async def messages(request: Request, key: ApiKey = Depends(require_api_key)):
    try:
        payload = await request.json()
    except Exception as e:  # noqa: BLE001
        raise anthropic_error(400, f"invalid JSON body: {e}") from e
    if not isinstance(payload, dict) or not payload.get("model") or not payload.get("messages"):
        raise anthropic_error(400, "model and messages are required")
    if payload.get("tools"):
        raise anthropic_error(400, "tool use (tools/tool_choice) 暂未支持")

    service = request.app.state.service
    try:
        service.check_key_limits(key)
    except QuotaExceededError as e:
        raise anthropic_error(429, str(e), "rate_limit_error") from e
    except RateLimitError as e:
        raise anthropic_error(429, str(e), "rate_limit_error") from e

    req = anthropic_to_chat_request(payload)
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"

    cache = getattr(request.app.state, "cache", None)
    cache_key = make_cache_key(payload) if cache is not None else None
    cached = cache.get(cache_key) if (cache is not None and cache_key) else None

    if cached is not None:
        headers = {"X-RevGate-Cache": "hit"}
        model = cached["model"]
        content = cached["content"]
        finish_reason = cached.get("finish_reason", "stop")
        usage = cached.get("usage")
        if req.stream:
            headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            return StreamingResponse(
                _replay_stream(msg_id, model, content, finish_reason, usage),
                media_type="text/event-stream",
                headers=headers,
            )
        return JSONResponse(_message_body(msg_id, model, content, finish_reason, usage), headers=headers)

    try:
        await service.ensure_model_available(req.model)
    except NoChannelError as e:
        raise anthropic_error(503, str(e), "overloaded_error") from e

    # ---------- 流式 ----------
    if req.stream:
        async def event_stream():
            model = req.model
            parts: list[str] = []
            finish_reason: str | None = None
            usage: dict | None = None
            ok = False
            yield _ev("message_start", {
                "type": "message_start",
                "message": {
                    "id": msg_id, "type": "message", "role": "assistant", "model": model,
                    "content": [], "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            })
            yield _ev("content_block_start", {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "text", "text": ""},
            })
            try:
                async for d in service.chat_stream(key, req):
                    if d.model:
                        model = d.model
                    if d.content:
                        parts.append(d.content)
                        yield _ev("content_block_delta", {
                            "type": "content_block_delta", "index": 0,
                            "delta": {"type": "text_delta", "text": d.content},
                        })
                    if d.finish_reason:
                        finish_reason = d.finish_reason
                    if d.usage:
                        usage = d.usage
                ok = True
                prompt_t, completion_t = _usage_from(usage)
                yield _ev("content_block_stop", {"type": "content_block_stop", "index": 0})
                yield _ev("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": _STOP_REASON.get(finish_reason or "stop", "end_turn"), "stop_sequence": None},
                    "usage": {"input_tokens": prompt_t, "output_tokens": completion_t},
                })
                yield _ev("message_stop", {"type": "message_stop"})
            except Exception as e:  # noqa: BLE001
                yield _ev("error", {"type": "error", "error": {"type": "api_error", "message": str(e)}})
            finally:
                if ok and cache is not None and cache_key and "".join(parts):
                    cache.set(cache_key, {
                        "model": model, "content": "".join(parts), "reasoning": "",
                        "finish_reason": finish_reason or "stop", "usage": usage,
                    })

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    # ---------- 非流式 ----------
    parts: list[str] = []
    finish_reason = "stop"
    usage: dict | None = None
    model = req.model
    try:
        async for d in service.chat_stream(key, req):
            if d.model:
                model = d.model
            if d.content:
                parts.append(d.content)
            if d.finish_reason:
                finish_reason = d.finish_reason
            if d.usage:
                usage = d.usage
    except ServiceBusyError as e:
        raise anthropic_error(503, str(e), "overloaded_error") from e
    except UpstreamError as e:
        raise anthropic_error(502, str(e), "api_error") from e
    except NoChannelError as e:
        raise anthropic_error(503, str(e), "overloaded_error") from e

    content = "".join(parts)
    if cache is not None and cache_key and content:
        cache.set(cache_key, {
            "model": model, "content": content, "reasoning": "",
            "finish_reason": finish_reason, "usage": usage,
        })
    return JSONResponse(_message_body(msg_id, model, content, finish_reason, usage))


def _replay_stream(msg_id: str, model: str, content: str, finish_reason: str, usage: dict | None):
    prompt_t, completion_t = _usage_from(usage)
    yield _ev("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": prompt_t, "output_tokens": 0},
        },
    })
    yield _ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    for i in range(0, len(content), 24):
        yield _ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": content[i:i + 24]}})
    yield _ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _ev("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": _STOP_REASON.get(finish_reason, "end_turn"), "stop_sequence": None},
        "usage": {"input_tokens": prompt_t, "output_tokens": completion_t},
    })
    yield _ev("message_stop", {"type": "message_stop"})