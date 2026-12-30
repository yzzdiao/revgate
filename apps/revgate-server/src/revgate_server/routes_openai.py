"""OpenAI 兼容接口：/v1/models、/v1/chat/completions（流式 + 非流式 + tools + 响应缓存 + 配额/限流）。"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from revgate_core import (
    ApiKey,
    AuthError,
    ChatRequest,
    NoChannelError,
    QuotaExceededError,
    RateLimitError,
    ServiceBusyError,
    UpstreamError,
    make_cache_key,
    merge_tool_call_fragments,
)

router = APIRouter(prefix="/v1")


def openai_error(status: int, message: str, err_type: str = "invalid_request_error", code: str | None = None):
    return HTTPException(status_code=status, detail={"error": {"message": message, "type": err_type, "code": code}})


def enforce_key_limits(service, key: ApiKey) -> None:
    """配额/RPM 检查：各协议路由共用。超限时抛对应异常，由路由转成协议错误体。"""
    try:
        service.check_key_limits(key)
    except QuotaExceededError as e:
        raise openai_error(429, str(e), "insufficient_quota", "quota_exceeded") from e
    except RateLimitError as e:
        raise openai_error(429, str(e), "rate_limit_error", "rate_limit_exceeded") from e


async def require_api_key(request: Request) -> ApiKey:
    raw = ""
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        raw = auth[7:].strip()
    elif request.headers.get("x-api-key"):
        # 兼容 Anthropic SDK 的鉴权头
        raw = request.headers["x-api-key"].strip()
    try:
        return await request.app.state.service.authenticate(raw)
    except AuthError as e:
        raise openai_error(401, str(e), "authentication_error", "invalid_api_key") from e


def _chunk_body(cmpl_id: str, created: int, model: str, delta: dict, finish: str | None = None, usage: dict | None = None) -> dict:
    body: dict[str, Any] = {
        "id": cmpl_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": ([{"index": 0, "delta": delta, "finish_reason": finish}] if finish is not None or delta else []),
    }
    if usage is not None:
        body["usage"] = usage
    return body


def _completion_body(
    cmpl_id: str,
    created: int,
    model: str,
    content: str,
    reasoning: str,
    finish_reason: str,
    usage: dict | None,
    tool_calls: list[dict] | None = None,
) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    if tool_calls:
        message["tool_calls"] = tool_calls
        if not content:
            # 与 OpenAI 行为一致：只有工具调用没有正文时 content 为 null
            message["content"] = None
    return {
        "id": cmpl_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _replay_stream(cmpl_id: str, created: int, model: str, content: str, reasoning: str, finish_reason: str, usage: dict | None):
    """把缓存结果重放成 SSE 流（与真实流式同构）。"""
    yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {'role': 'assistant', 'content': ''}), ensure_ascii=False)}\n\n"
    if reasoning:
        yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {'reasoning_content': reasoning}), ensure_ascii=False)}\n\n"
    for i in range(0, len(content), 24):
        yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {'content': content[i:i + 24]}), ensure_ascii=False)}\n\n"
    yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {}, finish=finish_reason or 'stop', usage=usage), ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


@router.get("/models")
async def list_models(request: Request, key: ApiKey = Depends(require_api_key)) -> dict:
    models = await request.app.state.service.list_models(key)
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "created": 0, "owned_by": "revgate"} for m in models],
    }


@router.post("/chat/completions")
async def chat_completions(request: Request, key: ApiKey = Depends(require_api_key)):
    try:
        payload = await request.json()
    except Exception as e:  # noqa: BLE001
        raise openai_error(400, f"invalid JSON body: {e}") from e

    if not isinstance(payload, dict) or not payload.get("model") or not payload.get("messages"):
        raise openai_error(400, "model and messages are required")

    service = request.app.state.service
    enforce_key_limits(service, key)

    req = ChatRequest.from_openai_payload(payload)
    cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    # 带工具调用的请求不走缓存（结果依赖外部工具执行，缓存语义不成立）
    has_tools = bool(payload.get("tools") or payload.get("functions"))
    cache = getattr(request.app.state, "cache", None)
    cache_key = f"{key.id}:{make_cache_key(payload)}" if (cache is not None and not has_tools) else None
    cached = cache.get(cache_key) if (cache is not None and cache_key) else None

    if cached is not None:
        headers = {"X-RevGate-Cache": "hit"}
        if req.stream:
            headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            return StreamingResponse(
                _replay_stream(cmpl_id, created, cached["model"], cached["content"], cached.get("reasoning", ""), cached.get("finish_reason", "stop"), cached.get("usage")),
                media_type="text/event-stream",
                headers=headers,
            )
        return JSONResponse(
            _completion_body(cmpl_id, created, cached["model"], cached["content"], cached.get("reasoning", ""), cached.get("finish_reason", "stop"), cached.get("usage")),
            headers=headers,
        )

    try:
        await service.ensure_model_available(req.model, key)
    except NoChannelError as e:
        raise openai_error(503, str(e), "service_unavailable", "no_channel") from e

    # ---------- 流式 ----------
    if req.stream:
        async def event_stream():
            model = req.model
            finish_reason: str | None = None
            usage: dict | None = None
            parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls_acc: list[dict] = []
            ok = False
            try:
                yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {'role': 'assistant', 'content': ''}), ensure_ascii=False)}\n\n"
                async for d in service.chat_stream(key, req):
                    if d.model:
                        model = d.model
                    delta: dict[str, Any] = {}
                    if d.content is not None:
                        delta["content"] = d.content
                        parts.append(d.content)
                    if d.reasoning is not None:
                        delta["reasoning_content"] = d.reasoning
                        reasoning_parts.append(d.reasoning)
                    if d.tool_calls:
                        merge_tool_call_fragments(tool_calls_acc, d.tool_calls)
                        delta["tool_calls"] = d.tool_calls
                    if delta:
                        yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, delta), ensure_ascii=False)}\n\n"
                    if d.finish_reason:
                        finish_reason = d.finish_reason
                    if d.usage:
                        usage = d.usage
                ok = True
                final_finish = finish_reason or ("tool_calls" if tool_calls_acc else "stop")
                yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {}, finish=final_finish, usage=usage), ensure_ascii=False)}\n\n"
            except Exception as e:  # noqa: BLE001 —— 流已开始，只能以错误帧结束
                err = {"error": {"message": str(e), "type": "upstream_error", "code": None}}
                yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
            finally:
                if ok and cache is not None and cache_key and ("".join(parts) or "".join(reasoning_parts)):
                    cache.set(cache_key, {
                        "model": model,
                        "content": "".join(parts),
                        "reasoning": "".join(reasoning_parts),
                        "finish_reason": finish_reason or "stop",
                        "usage": usage,
                    })
            yield "data: [DONE]\n\n"

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    # ---------- 非流式 ----------
    parts = []
    reasoning_parts = []
    tool_calls_acc = []
    finish_reason = "stop"
    usage = None
    model = req.model
    try:
        async for d in service.chat_stream(key, req):
            if d.model:
                model = d.model
            if d.content:
                parts.append(d.content)
            if d.reasoning:
                reasoning_parts.append(d.reasoning)
            if d.tool_calls:
                merge_tool_call_fragments(tool_calls_acc, d.tool_calls)
            if d.finish_reason:
                finish_reason = d.finish_reason
            if d.usage:
                usage = d.usage
    except ServiceBusyError as e:
        raise openai_error(503, str(e), "service_unavailable", "channels_busy") from e
    except UpstreamError as e:
        raise openai_error(502, str(e), "upstream_error", "upstream_failed") from e
    except NoChannelError as e:
        raise openai_error(503, str(e), "service_unavailable", "no_channel") from e

    content = "".join(parts)
    reasoning = "".join(reasoning_parts)
    if tool_calls_acc and finish_reason == "stop":
        finish_reason = "tool_calls"
    if cache is not None and cache_key and (content or reasoning):
        cache.set(cache_key, {
            "model": model,
            "content": content,
            "reasoning": reasoning,
            "finish_reason": finish_reason,
            "usage": usage,
        })
    return JSONResponse(_completion_body(cmpl_id, created, model, content, reasoning, finish_reason, usage, tool_calls_acc or None))