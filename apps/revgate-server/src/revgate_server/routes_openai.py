"""OpenAI 兼容接口：/v1/models、/v1/chat/completions（流式 + 非流式）。"""
from __future__ import annotations

import json
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from revgate_core import ApiKey, AuthError, ChatRequest, NoChannelError, UpstreamError

router = APIRouter(prefix="/v1")


def openai_error(status: int, message: str, err_type: str = "invalid_request_error", code: str | None = None):
    return HTTPException(status_code=status, detail={"error": {"message": message, "type": err_type, "code": code}})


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
    body = {
        "id": cmpl_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": ([{"index": 0, "delta": delta, "finish_reason": finish}] if finish is not None or delta else []),
    }
    if usage is not None:
        body["usage"] = usage
    return body


@router.get("/models")
async def list_models(request: Request, key: ApiKey = Depends(require_api_key)) -> dict:
    models = await request.app.state.service.list_models()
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

    req = ChatRequest.from_openai_payload(payload)
    service = request.app.state.service
    cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    try:
        await service.ensure_model_available(req.model)
    except NoChannelError as e:
        raise openai_error(503, str(e), "service_unavailable", "no_channel") from e

    # ---------- 流式 ----------
    if req.stream:
        async def event_stream():
            model = req.model
            finish_reason: str | None = None
            usage: dict | None = None
            try:
                yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {'role': 'assistant', 'content': ''}), ensure_ascii=False)}\n\n"
                async for d in service.chat_stream(key, req):
                    if d.model:
                        model = d.model
                    if d.content is not None or d.reasoning is not None:
                        delta = {}
                        if d.content is not None:
                            delta["content"] = d.content
                        if d.reasoning is not None:
                            delta["reasoning_content"] = d.reasoning
                        yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, delta), ensure_ascii=False)}\n\n"
                    if d.finish_reason:
                        finish_reason = d.finish_reason
                    if d.usage:
                        usage = d.usage
                yield f"data: {json.dumps(_chunk_body(cmpl_id, created, model, {}, finish=finish_reason or 'stop', usage=usage), ensure_ascii=False)}\n\n"
            except Exception as e:  # noqa: BLE001 —— 流已开始，只能以错误帧结束
                err = {"error": {"message": str(e), "type": "upstream_error", "code": None}}
                yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    # ---------- 非流式 ----------
    parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason = "stop"
    usage: dict | None = None
    model = req.model
    try:
        async for d in service.chat_stream(key, req):
            if d.model:
                model = d.model
            if d.content:
                parts.append(d.content)
            if d.reasoning:
                reasoning_parts.append(d.reasoning)
            if d.finish_reason:
                finish_reason = d.finish_reason
            if d.usage:
                usage = d.usage
    except UpstreamError as e:
        raise openai_error(502, str(e), "upstream_error", "upstream_failed") from e
    except NoChannelError as e:
        raise openai_error(503, str(e), "service_unavailable", "no_channel") from e

    message: dict = {"role": "assistant", "content": "".join(parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    body = {
        "id": cmpl_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    return JSONResponse(body)