"""函数调用「提示词模拟」层（v0.8.1）。

有些上游（例如 DeepSeek 网页版）没有 OpenAI 的 tools 协议，但客户端（Agent/IDE 插件）
一定会带 tools 发请求。这里把 tools 编译成系统提示，让模型用约定标记输出工具调用，
再把标记解析回标准 OpenAI `tool_calls`，客户端无需任何改动即可使用。

设计要点：
- 只做纯文本层面的转换，不依赖具体适配器实现；
- 流式解析要能处理「标记被切在多个 chunk 里」的情况，避免把半截标记吐给客户端；
- 解析失败时降级为普通正文（宁可少一次工具调用，也不能吞掉模型的回答）。
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

from .adapter import ChatRequest, Delta

TOOL_CALL_OPEN = "<tool_call>"
TOOL_CALL_CLOSE = "</tool_call>"

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def text_of(content: Any) -> str:
    """把 OpenAI 的 content（字符串或分段数组）拉平成纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content)


def _tool_specs(tools: list | None, functions: list | None) -> list[dict]:
    """统一 OpenAI 新旧两种写法：tools=[{type:function,function:{...}}] / functions=[{name,...}]。"""
    specs: list[dict] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if isinstance(fn, dict) and fn.get("name"):
            specs.append(fn)
    for f in functions or []:
        if isinstance(f, dict) and f.get("name"):
            specs.append(f)
    return specs


def _compact_params(params: Any, max_items: int = 12) -> str:
    """把 JSON Schema 参数压成 a:string, b?:integer 这种紧凑签名。"""
    if not isinstance(params, dict):
        return ""
    props = params.get("properties")
    if not isinstance(props, dict):
        return ""
    required = set(params.get("required") or []) if isinstance(params.get("required"), list) else set()
    parts: list[str] = []
    for name, spec in list(props.items())[:max_items]:
        typ = ""
        if isinstance(spec, dict):
            typ = str(spec.get("type") or ("enum" if spec.get("enum") else ""))
            if spec.get("items") and isinstance(spec["items"], dict):
                typ = f"array<{spec['items'].get('type') or 'any'}>"
        parts.append(f"{name}{'' if name in required else '?'}:{typ or 'any'}")
    if len(props) > max_items:
        parts.append(f"...共 {len(props)} 个参数")
    return ", ".join(parts)


def build_tool_instructions(
    tools: list | None,
    functions: list | None,
    tool_choice: Any = None,
    names: list[str] | None = None,
    *,
    compact: bool = True,
    max_chars: int = 12000,
) -> str:
    """把工具定义编译成一段系统提示。

    ``compact=True``（默认）只写「函数签名 + 截断描述」，比整份 JSON Schema 小一个数量级，
    避免把网页版的输入长度顶爆；``max_chars`` 是工具区总预算，超出的工具只留名字。
    """
    specs = _tool_specs(tools, functions)
    if names:
        want = set(names)
        specs = [s for s in specs if s.get("name") in want] or specs
    if not specs:
        return ""
    head = [
        "# 工具调用协议",
        "你可以使用下面列出的工具。需要调用工具时，只输出一个工具调用块，不要附加任何解释文字：",
        f'{TOOL_CALL_OPEN}{{"name": "工具名", "arguments": {{...}}}}{TOOL_CALL_CLOSE}',
        "",
        "可用工具：",
    ]
    body: list[str] = []
    skipped: list[str] = []
    used = sum(len(x) + 1 for x in head)
    for s in specs:
        desc = str(s.get("description") or "").strip().replace("\n", " ")
        if compact:
            desc = desc[:160]
            sig = _compact_params(s.get("parameters") or s.get("input_schema"))
            line = f"- {s['name']}({sig}): {desc}" if sig else f"- {s['name']}: {desc}"
        else:
            params = s.get("parameters") or s.get("input_schema") or {"type": "object", "properties": {}}
            try:
                params_text = json.dumps(params, ensure_ascii=False)
            except (TypeError, ValueError):
                params_text = '{"type": "object", "properties": {}}'
            line = f"- {s['name']}: {desc}\n  参数 JSON Schema: {params_text}"
        if used + len(line) > max_chars and body:
            skipped.append(s["name"])
            continue
        body.append(line)
        used += len(line) + 1
    tail = [
        "",
        "规则：",
        "1. 参数必须是合法 JSON 对象，字段名与上面的签名一致；",
        "2. 每一轮最多调用一个工具，调用完等工具结果再继续；",
        "3. 不需要工具时正常用自然语言回答，不要输出工具调用块；",
    ]
    choice = tool_choice
    if isinstance(choice, str) and choice == "required":
        tail.append("4. 本轮必须调用一个工具。")
    elif isinstance(choice, str) and choice == "none":
        return ""
    elif isinstance(choice, dict):
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
        if fn.get("name"):
            tail.append(f"4. 本轮只能调用工具 {fn['name']}。")
    if skipped:
        tail.append(f"（另有 {len(skipped)} 个工具因篇幅省略：{'、'.join(skipped[:20])}）")
    return "\n".join(head + body + tail)


def flatten_messages_for_emulation(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 tool / assistant.tool_calls 消息改写成纯文本，便于无工具协议的上游理解。"""
    out: list[dict[str, Any]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role"))
        if role == "tool":
            name = m.get("name") or m.get("tool_call_id") or "tool"
            out.append({"role": "user", "content": f"[工具 {name} 返回结果]\n{text_of(m.get('content'))}"})
        elif role == "assistant" and m.get("tool_calls"):
            parts: list[str] = []
            body = text_of(m.get("content"))
            if body:
                parts.append(body)
            for tc in m.get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                parts.append(f"[已调用工具 {fn.get('name')}，参数 {fn.get('arguments') or '{}'}]")
            out.append({"role": "assistant", "content": "\n".join(parts)})
        else:
            out.append({"role": role, "content": m.get("content")})
    return out


def _append_system(messages: list[dict[str, Any]], instruction: str) -> list[dict[str, Any]]:
    """把工具说明塞进系统消息（已有 system 就追加，没有就插到最前面）。"""
    msgs = [dict(m) for m in messages]
    for m in msgs:
        if str(m.get("role")) == "system":
            m["content"] = (text_of(m.get("content")) + "\n\n" + instruction).strip()
            return msgs
    msgs.insert(0, {"role": "system", "content": instruction})
    return msgs


def build_emulated_request(req: ChatRequest, names: list[str] | None = None, *, compact: bool = True) -> ChatRequest:
    """构造给「不支持 tools」的适配器用的等效请求：tools 编译成提示，其余字段原样保留。"""
    tools = req.extra.get("tools")
    functions = req.extra.get("functions")
    choice = req.extra.get("tool_choice")
    if isinstance(choice, str) and choice == "none":
        instruction = ""
    else:
        instruction = build_tool_instructions(tools, functions, choice, names, compact=compact)
    messages = flatten_messages_for_emulation(req.messages)
    if instruction:
        messages = _append_system(messages, instruction)
    extra = {k: v for k, v in (req.extra or {}).items() if k not in ("tools", "functions", "tool_choice", "parallel_tool_calls")}
    # 标记「工具回合」：客户端把上一轮工具结果发回来了，适配器可据此续用同一个上游会话
    if any(str(m.get("role")) == "tool" for m in req.messages or [] if isinstance(m, dict)):
        extra["_tool_continuation"] = True
    return ChatRequest(
        model=req.model,
        messages=messages,
        stream=req.stream,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
        extra=extra,
    )


def _parse_payload(raw: str) -> list[dict[str, Any]]:
    """从一段文本里解析出工具调用列表（尽力而为，解析失败返回空）。"""
    text = (raw or "").strip()
    if not text:
        return []
    candidates: list[str] = [text]
    m = _FENCE_RE.search(text)
    if m:
        candidates.append(m.group(1))
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (TypeError, ValueError):
            continue
        items = data if isinstance(data, list) else [data]
        calls: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            fn = item.get("function") if isinstance(item.get("function"), dict) else item
            name = fn.get("name") or fn.get("tool") or fn.get("tool_name")
            if not name:
                continue
            args = fn.get("arguments", fn.get("parameters", fn.get("args", {})))
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except (TypeError, ValueError):
                    args = args  # 保留原始字符串，交给客户端处理
            calls.append({"name": str(name), "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)})
        if calls:
            return calls
    return []


def _tool_delta(calls: list[dict[str, Any]], start_index: int = 0) -> Delta:
    fragments = []
    for i, c in enumerate(calls):
        fragments.append(
            {
                "index": start_index + i,
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": c["name"], "arguments": c["arguments"]},
            }
        )
    return Delta(tool_calls=fragments)


def _longest_marker_prefix_suffix(text: str, marker: str) -> int:
    """text 结尾有多长的后缀正好是 marker 的真前缀（用于流式时把标记切开的情况）。"""
    max_len = min(len(text), len(marker) - 1)
    for n in range(max_len, 0, -1):
        if text.endswith(marker[:n]):
            return n
    return 0


async def emulate_tool_calls(stream: AsyncIterator[Delta], *, has_tools: bool = True) -> AsyncIterator[Delta]:
    """把上游正文里的 <tool_call> 块解析成标准 tool_calls 增量。

    - 非工具请求（has_tools=False）原样透传；
    - 正文中没出现工具调用块时，行为与普通流完全一致（只是多了一层缓冲）。
    """
    if not has_tools:
        async for d in stream:
            yield d
        return

    buf = ""            # 尚未决定归属的正文（含可能的半截标记 / 工具块内部文本）
    inside = False      # 是否正处于 <tool_call> ... </tool_call> 之间
    pending_final: Delta | None = None   # 暂存带 finish_reason 的收尾 Delta
    tool_index = 0
    emitted_tool = False

    async for d in stream:
        if d.reasoning and not d.content and not d.tool_calls:
            yield d  # 思考过程原样透传
            continue
        if d.tool_calls:
            # 上游原生吐了 tool_calls（极少见），直接透传
            emitted_tool = True
            for tc in d.tool_calls:
                tc["index"] = tool_index
                tool_index += 1
            yield d
            continue
        if d.finish_reason is not None or d.usage:
            # 收尾 Delta 先缓存：等缓冲区处理完再决定 finish_reason 是 stop 还是 tool_calls
            pending_final = Delta(finish_reason=d.finish_reason, usage=d.usage, model=d.model)
        if d.content:
            buf += d.content

        # 解析缓冲区：普通正文即时下发；工具块内容一直攒到闭合标记再解析
        while True:
            if not inside:
                idx = buf.find(TOOL_CALL_OPEN)
                if idx < 0:
                    keep = _longest_marker_prefix_suffix(buf, TOOL_CALL_OPEN)
                    emit = buf[: len(buf) - keep] if keep else buf
                    buf = buf[len(buf) - keep :] if keep else ""
                    if emit:
                        yield Delta(content=emit)
                    break
                if idx:
                    yield Delta(content=buf[:idx])
                inside = True
                buf = buf[idx + len(TOOL_CALL_OPEN) :]
            else:
                end = buf.find(TOOL_CALL_CLOSE)
                if end < 0:
                    break  # 闭合标记还没到，继续攒（工具参数通常很短）
                raw = buf[:end]
                buf = buf[end + len(TOOL_CALL_CLOSE) :]
                inside = False
                calls = _parse_payload(raw)
                if calls:
                    emitted_tool = True
                    yield _tool_delta(calls, tool_index)
                    tool_index += len(calls)
                elif raw.strip():
                    # 解析失败：把原文当正文还给客户端，不吞内容
                    yield Delta(content=TOOL_CALL_OPEN + raw + TOOL_CALL_CLOSE)

    # 流结束：闭合标记缺失时也尽力解析一次
    if inside and buf.strip():
        calls = _parse_payload(buf)
        inside = False
        if calls:
            emitted_tool = True
            yield _tool_delta(calls, tool_index)
            tool_index += len(calls)
            buf = ""
        else:
            yield Delta(content=TOOL_CALL_OPEN + buf)
            buf = ""
    elif inside:
        yield Delta(content=TOOL_CALL_OPEN)
        inside = False
        buf = ""

    if buf:
        # 收尾时剩下 ```json 代码块形态的工具调用，尽力解析
        calls = _parse_payload(buf) if ("```" in buf or TOOL_CALL_OPEN in buf) else []
        if calls:
            emitted_tool = True
            yield _tool_delta(calls, tool_index)
            tool_index += len(calls)
        else:
            yield Delta(content=buf)
        buf = ""

    if pending_final is not None:
        finish = "tool_calls" if emitted_tool else pending_final.finish_reason
        yield Delta(finish_reason=finish, usage=pending_final.usage, model=pending_final.model)
    elif emitted_tool:
        yield Delta(finish_reason="tool_calls")
