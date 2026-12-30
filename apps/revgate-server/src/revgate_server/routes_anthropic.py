"""Anthropic 兼容接口：/v1/messages（Claude Code / Cline 等客户端直连用）。

把 Anthropic Messages 协议翻译成内部 ChatRequest，复用同一套选渠道 / 失败切换 / 限流 / 缓存逻辑；
响应再翻译回 Anthropic 的 message / SSE 事件流。

v0.3 起支持工具调用与思考块：
- 请求侧：`tools` / `tool_choice` → OpenAI `tools` / `tool_choice`；assistant 的 `tool_use` 块 → `tool_calls`；
  user 的 `tool_result` 块 → `role:"tool"` 消息；assistant 的 `thinking` 块 → `reasoning_content`
  （DeepSeek 带 tools 时强制要求历史 assistant 回传 reasoning_content，缺失会 400）
- 响应侧：上游 `reasoning_content` → Anthropic `thinking` 块（带合成 signature 供客户端回传）；
  `tool_calls` → `tool_use` 块；流式下 thinking/text/tool_use 各自成块，按 Anthropic SSE 事件顺序输出
"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from revgate_core import (
    ApiKey,
    ChatRequest,
    NoChannelError,
    ServiceBusyError,
    UpstreamError,
    make_cache_key,
    merge_tool_call_fragments,
)

from .routes_openai import enforce_key_limits, require_api_key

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


def _synthetic_signature(text: str) -> str:
    """给思考块生成一个确定性的非空 signature（客户端只原样回传，不校验内容）。"""
    return "revgate-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _parse_tool_input(raw: Any) -> dict:
    """把 OpenAI function.arguments(JSON 字符串) 解析为 Anthropic tool_use.input(dict)。"""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {"value": val}
    except (ValueError, TypeError):
        # 上游给了截断/非法 JSON：尽量保留原文，避免客户端整轮失败
        return {"__raw_arguments__": str(raw)}


def _convert_tools(body: dict[str, Any]) -> tuple[list[dict[str, Any]], Any]:
    """Anthropic tools / tool_choice → OpenAI tools / tool_choice。"""
    tools: list[dict[str, Any]] = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        name = t.get("name")
        schema = t.get("input_schema") if isinstance(t.get("input_schema"), dict) else t.get("parameters")
        if not name or not isinstance(schema, dict):
            # 跳过 Anthropic 服务端内置工具（无 input_schema，例如 web_search_20250305 / bash_20250124）
            continue
        fn: dict[str, Any] = {"name": name, "parameters": schema}
        if t.get("description"):
            fn["description"] = t["description"]
        tools.append({"type": "function", "function": fn})

    tc: Any = None
    raw_tc = body.get("tool_choice")
    if isinstance(raw_tc, dict):
        typ = raw_tc.get("type")
        if typ == "auto":
            tc = "auto"
        elif typ == "any":
            tc = "required"
        elif typ == "none":
            tc = "none"
        elif typ == "tool" and raw_tc.get("name"):
            tc = {"type": "function", "function": {"name": raw_tc["name"]}}
    elif isinstance(raw_tc, str) and raw_tc in ("auto", "required", "none"):
        tc = raw_tc
    return tools, tc


def _convert_thinking(body: dict[str, Any], extra: dict[str, Any]) -> None:
    """Anthropic 的 thinking / output_config → DeepSeek 的 thinking / reasoning_effort。"""
    raw = body.get("thinking")
    if isinstance(raw, dict):
        typ = str(raw.get("type") or "").lower()
        if typ in ("enabled", "adaptive", "auto"):
            extra["thinking"] = {"type": "enabled"}
        elif typ in ("disabled", "none"):
            extra["thinking"] = {"type": "disabled"}
    elif raw is False:
        extra["thinking"] = {"type": "disabled"}
    oc = body.get("output_config")
    if isinstance(oc, dict) and oc.get("effort"):
        effort = str(oc["effort"]).lower()
        # DeepSeek 支持 low / high / max；medium 归一到 high
        extra["reasoning_effort"] = "high" if effort == "medium" else effort


def _convert_messages(body: dict[str, Any], inject_reasoning: bool = True) -> list[dict[str, Any]]:
    """Anthropic messages（含 thinking / tool_use / tool_result 块）→ OpenAI messages。"""
    messages: list[dict[str, Any]] = []
    system = body.get("system")
    if system:
        sys_text = system if isinstance(system, str) else _flatten_content(system)
        if sys_text.strip():
            messages.append({"role": "system", "content": sys_text})

    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            messages.append({"role": role, "content": str(content or "")})
            continue

        if role == "assistant":
            texts: list[str] = []
            thinking: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    texts.append(str(b.get("text", "")))
                elif bt == "thinking":
                    thinking.append(str(b.get("thinking", "")))
                elif bt == "redacted_thinking":
                    continue  # 加密内容无法还原成明文思考
                elif bt == "tool_use":
                    args = b.get("input")
                    tool_calls.append({
                        "id": b.get("id") or f"call_{uuid.uuid4().hex[:20]}",
                        "type": "function",
                        "function": {
                            "name": b.get("name", ""),
                            "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False),
                        },
                    })
            if tool_calls:
                msg: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None, "tool_calls": tool_calls}
                reasoning_text = "".join(thinking)
                if reasoning_text:
                    msg["reasoning_content"] = reasoning_text
                elif inject_reasoning:
                    # DeepSeek 带 tools 时要求历史 assistant 必须带 reasoning_content 字段，缺失报 400
                    msg["reasoning_content"] = ""
                messages.append(msg)
            else:
                msg = {"role": "assistant", "content": "\n".join(texts)}
                reasoning_text = "".join(thinking)
                if reasoning_text:
                    msg["reasoning_content"] = reasoning_text
                messages.append(msg)
        else:
            texts = []
            tool_results: list[dict[str, Any]] = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    texts.append(str(b.get("text", "")))
                elif bt == "image":
                    texts.append("[image]")
                elif bt == "tool_result":
                    tool_results.append(b)
            for tr in tool_results:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tr.get("tool_use_id", ""),
                    "content": _flatten_content(tr.get("content", "")),
                })
            if texts or not tool_results:
                messages.append({"role": "user", "content": "\n".join(texts)})
    return messages


def anthropic_to_chat_request(body: dict[str, Any], inject_reasoning_content: bool = True) -> ChatRequest:
    extra: dict[str, Any] = {}
    if body.get("top_p") is not None:
        extra["top_p"] = body["top_p"]
    if body.get("stop_sequences"):
        extra["stop"] = body["stop_sequences"]
    tools, tool_choice = _convert_tools(body)
    if tools:
        extra["tools"] = tools
        if tool_choice is not None:
            extra["tool_choice"] = tool_choice
    _convert_thinking(body, extra)
    return ChatRequest(
        model=body.get("model", ""),
        messages=_convert_messages(body, inject_reasoning=inject_reasoning_content),
        stream=bool(body.get("stream", False)),
        temperature=body.get("temperature"),
        max_tokens=body.get("max_tokens"),
        extra=extra,
    )


def _usage_from(usage: dict | None) -> tuple[int, int]:
    u = usage or {}
    return int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)


def _content_blocks(content: str, reasoning: str, tool_calls: list[dict] | None) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if reasoning:
        blocks.append({"type": "thinking", "thinking": reasoning, "signature": _synthetic_signature(reasoning)})
    if content or not tool_calls:
        blocks.append({"type": "text", "text": content})
    for tc in tool_calls or []:
        fn = tc.get("function") or {}
        blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:20]}",
            "name": fn.get("name", ""),
            "input": _parse_tool_input(fn.get("arguments")),
        })
    return blocks


def _stop_reason(finish_reason: str | None, has_tools: bool) -> str:
    if has_tools and (not finish_reason or finish_reason in ("stop", "tool_calls", "function_call")):
        return "tool_use"
    return _STOP_REASON.get(finish_reason or "stop", "end_turn")


def _message_body(
    msg_id: str,
    model: str,
    content: str,
    reasoning: str,
    tool_calls: list[dict] | None,
    finish_reason: str | None,
    usage: dict | None,
) -> dict:
    prompt_t, completion_t = _usage_from(usage)
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": _content_blocks(content, reasoning, tool_calls),
        "stop_reason": _stop_reason(finish_reason, bool(tool_calls)),
        "stop_sequence": None,
        "usage": {"input_tokens": prompt_t, "output_tokens": completion_t},
    }


def _ev(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class _AnthropicStreamState:
    """把 OpenAI 风格的增量（reasoning / content / tool_calls 片段）编排成 Anthropic SSE 内容块事件流。"""

    def __init__(self) -> None:
        self.next_index = 0
        self.active_kind: str | None = None  # "thinking" | "text" | "tool:<i>"
        self.active_index = -1
        self.active_buf: list[str] = []
        self.tool_blocks: dict[int, int] = {}  # OpenAI tool_calls.index → Anthropic content block index
        self.closed_tools: set[int] = set()

    # ---- 内容块开关 ----
    def _close(self) -> list[str]:
        if self.active_kind is None:
            return []
        ev: list[str] = []
        if self.active_kind == "thinking":
            sig = _synthetic_signature("".join(self.active_buf))
            ev.append(_ev("content_block_delta", {
                "type": "content_block_delta", "index": self.active_index,
                "delta": {"type": "signature_delta", "signature": sig},
            }))
        elif self.active_kind.startswith("tool:"):
            self.closed_tools.add(int(self.active_kind.split(":", 1)[1]))
        ev.append(_ev("content_block_stop", {"type": "content_block_stop", "index": self.active_index}))
        self.active_kind = None
        self.active_buf = []
        return ev

    # ---- 增量事件 ----
    def on_reasoning(self, text: str) -> list[str]:
        ev: list[str] = []
        if self.active_kind != "thinking":
            ev += self._close()
            self.active_index = self.next_index
            self.next_index += 1
            self.active_kind = "thinking"
            self.active_buf = []
            ev.append(_ev("content_block_start", {
                "type": "content_block_start", "index": self.active_index,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            }))
        self.active_buf.append(text)
        ev.append(_ev("content_block_delta", {
            "type": "content_block_delta", "index": self.active_index,
            "delta": {"type": "thinking_delta", "thinking": text},
        }))
        return ev

    def on_text(self, text: str) -> list[str]:
        ev: list[str] = []
        if self.active_kind != "text":
            ev += self._close()
            self.active_index = self.next_index
            self.next_index += 1
            self.active_kind = "text"
            ev.append(_ev("content_block_start", {
                "type": "content_block_start", "index": self.active_index,
                "content_block": {"type": "text", "text": ""},
            }))
        ev.append(_ev("content_block_delta", {
            "type": "content_block_delta", "index": self.active_index,
            "delta": {"type": "text_delta", "text": text},
        }))
        return ev

    def on_tool_fragments(self, fragments: list[dict]) -> list[str]:
        ev: list[str] = []
        for frag in fragments or []:
            tidx = int(frag.get("index", 0) or 0)
            if tidx in self.closed_tools:
                continue  # 该工具块已关闭，丢弃迟到的碎片
            fn = frag.get("function") or {}
            if tidx not in self.tool_blocks:
                ev += self._close()
                block_index = self.next_index
                self.next_index += 1
                self.tool_blocks[tidx] = block_index
                self.active_kind = f"tool:{tidx}"
                self.active_index = block_index
                ev.append(_ev("content_block_start", {
                    "type": "content_block_start", "index": block_index,
                    "content_block": {
                        "type": "tool_use",
                        "id": frag.get("id") or f"toolu_{uuid.uuid4().hex[:20]}",
                        "name": fn.get("name") or "",
                        "input": {},
                    },
                }))
            block_index = self.tool_blocks[tidx]
            args = fn.get("arguments")
            if args:
                ev.append(_ev("content_block_delta", {
                    "type": "content_block_delta", "index": block_index,
                    "delta": {"type": "input_json_delta", "partial_json": args},
                }))
        return ev

    def close(self) -> list[str]:
        return self._close()


def _message_start(msg_id: str, model: str) -> str:
    return _ev("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })


def _message_end(finish_reason: str | None, usage: dict | None, has_tools: bool) -> list[str]:
    prompt_t, completion_t = _usage_from(usage)
    return [
        _ev("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": _stop_reason(finish_reason, has_tools), "stop_sequence": None},
            "usage": {"input_tokens": prompt_t, "output_tokens": completion_t},
        }),
        _ev("message_stop", {"type": "message_stop"}),
    ]


def _replay_stream(
    msg_id: str,
    model: str,
    content: str,
    reasoning: str,
    finish_reason: str | None,
    usage: dict | None,
    tool_calls: list[dict] | None = None,
):
    """把缓存结果重放成 Anthropic SSE（与真实流式同构）。"""
    yield _message_start(msg_id, model)
    st = _AnthropicStreamState()
    if reasoning:
        for i in range(0, len(reasoning), 64):
            for e in st.on_reasoning(reasoning[i:i + 64]):
                yield e
    if content or not tool_calls:
        for i in range(0, len(content), 24):
            for e in st.on_text(content[i:i + 24]):
                yield e
    for i, tc in enumerate(tool_calls or []):
        fn = tc.get("function") or {}
        for e in st.on_tool_fragments([{"index": i, "id": tc.get("id"), "function": fn}]):
            yield e
    for e in st.close():
        yield e
    for e in _message_end(finish_reason, usage, bool(tool_calls)):
        yield e


@router.post("/messages")
async def messages(request: Request, key: ApiKey = Depends(require_api_key)):
    try:
        payload = await request.json()
    except Exception as e:  # noqa: BLE001
        raise anthropic_error(400, f"invalid JSON body: {e}") from e
    if not isinstance(payload, dict) or not payload.get("model") or not payload.get("messages"):
        raise anthropic_error(400, "model and messages are required")

    service = request.app.state.service
    enforce_key_limits(service, key)

    cfg = request.app.state.config
    inject_reasoning = bool(getattr(cfg.gateway, "inject_reasoning_content", True))
    req = anthropic_to_chat_request(payload, inject_reasoning_content=inject_reasoning)
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"

    has_tools = bool(req.extra.get("tools"))
    cache = getattr(request.app.state, "cache", None)
    cache_key = f"{key.id}:{make_cache_key(payload)}" if (cache is not None and not has_tools) else None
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
                _replay_stream(msg_id, model, content, cached.get("reasoning", ""), finish_reason, usage),
                media_type="text/event-stream",
                headers=headers,
            )
        return JSONResponse(_message_body(msg_id, model, content, cached.get("reasoning", ""), None, finish_reason, usage), headers=headers)

    try:
        await service.ensure_model_available(req.model, key)
    except NoChannelError as e:
        raise anthropic_error(503, str(e), "overloaded_error") from e

    # ---------- 流式 ----------
    if req.stream:
        async def event_stream():
            model = req.model
            parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls_acc: list[dict] = []
            finish_reason: str | None = None
            usage: dict | None = None
            ok = False
            st = _AnthropicStreamState()
            yield _message_start(msg_id, model)
            try:
                async for d in service.chat_stream(key, req):
                    if d.model:
                        model = d.model
                    if d.reasoning:
                        reasoning_parts.append(d.reasoning)
                        for e in st.on_reasoning(d.reasoning):
                            yield e
                    if d.content:
                        parts.append(d.content)
                        for e in st.on_text(d.content):
                            yield e
                    if d.tool_calls:
                        merge_tool_call_fragments(tool_calls_acc, d.tool_calls)
                        for e in st.on_tool_fragments(d.tool_calls):
                            yield e
                    if d.finish_reason:
                        finish_reason = d.finish_reason
                    if d.usage:
                        usage = d.usage
                ok = True
                for e in st.close():
                    yield e
                for e in _message_end(finish_reason, usage, bool(tool_calls_acc)):
                    yield e
            except Exception as e:  # noqa: BLE001
                yield _ev("error", {"type": "error", "error": {"type": "api_error", "message": str(e)}})
            finally:
                if ok and cache is not None and cache_key and ("".join(parts) or "".join(reasoning_parts)):
                    cache.set(cache_key, {
                        "model": model,
                        "content": "".join(parts),
                        "reasoning": "".join(reasoning_parts),
                        "finish_reason": finish_reason or "stop",
                        "usage": usage,
                    })

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)

    # ---------- 非流式 ----------
    parts = []
    reasoning_parts = []
    tool_calls_acc = []
    finish_reason: str | None = None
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
        raise anthropic_error(503, str(e), "overloaded_error") from e
    except UpstreamError as e:
        raise anthropic_error(502, str(e), "api_error") from e
    except NoChannelError as e:
        raise anthropic_error(503, str(e), "overloaded_error") from e

    content = "".join(parts)
    reasoning = "".join(reasoning_parts)
    if cache is not None and cache_key and (content or reasoning):
        cache.set(cache_key, {
            "model": model,
            "content": content,
            "reasoning": reasoning,
            "finish_reason": finish_reason or "stop",
            "usage": usage,
        })
    return JSONResponse(_message_body(msg_id, model, content, reasoning, tool_calls_acc or None, finish_reason, usage))