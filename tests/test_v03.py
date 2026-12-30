"""v0.3 新能力测试：工具调用（OpenAI / Anthropic）、thinking 块双向映射、DeepSeek 专用适配器。"""
from __future__ import annotations

import json

import httpx

from revgate_core import ChatRequest, get_adapter_class, merge_tool_call_fragments
from revgate_adapters.deepseek import DeepSeekAdapter
from revgate_server.routes_anthropic import anthropic_to_chat_request


def _tools_cls():
    # 注意：热重载测试会 reload conftest 模块，注册表里的类对象可能是新的，统一从注册表取
    return get_adapter_class("mock-tools")



def _parse_sse(text: str):
    out = []
    for line in text.splitlines():
        if line.startswith("data: "):
            data = line[6:].strip()
            out.append(data if data == "[DONE]" else json.loads(data))
    return out


def _parse_anthropic_sse(text: str):
    out = []
    cur = None
    for line in text.splitlines():
        if line.startswith("event: "):
            cur = line[7:].strip()
        elif line.startswith("data: "):
            out.append((cur, json.loads(line[6:].strip())))
    return out


def _tools_body(stream: bool = False, text: str = "请 call_tool") -> dict:
    return {
        "model": "tool-model",
        "max_tokens": 256,
        "stream": stream,
        "tools": [{
            "name": "get_weather",
            "description": "查询天气",
            "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        }],
        "tool_choice": {"type": "auto"},
        "messages": [{"role": "user", "content": text}],
    }


# ================================================================ 单元：工具片段合并 / Anthropic 请求翻译
def test_merge_tool_call_fragments():
    acc: list[dict] = []
    merge_tool_call_fragments(acc, [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "f", "arguments": ""}}])
    merge_tool_call_fragments(acc, [{"index": 0, "function": {"arguments": '{"a":'}}])
    merge_tool_call_fragments(acc, [{"index": 0, "function": {"arguments": "1}"}}])
    merge_tool_call_fragments(acc, [{"index": 1, "id": "call_2", "function": {"name": "g", "arguments": "{}"}}])
    assert len(acc) == 2
    assert acc[0] == {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": '{"a":1}'}}
    assert acc[1]["id"] == "call_2" and acc[1]["function"] == {"name": "g", "arguments": "{}"}


def test_anthropic_request_conversion_tools_and_thinking():
    body = {
        "model": "deepseek-v4-pro",
        "max_tokens": 100,
        "system": [{"type": "text", "text": "系统提示"}],
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "output_config": {"effort": "medium"},
        "tool_choice": {"type": "any"},
        "tools": [
            {"name": "get_weather", "description": "查天气", "input_schema": {"type": "object"}},
            {"name": "web_search", "type": "web_search_20250305"},  # 服务端内置工具：无 input_schema，应被跳过
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "南京天气"}]},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "先查天气", "signature": "sig-1"},
                {"type": "text", "text": "我来查一下"},
                {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "南京"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "晴 25℃"}]},
                {"type": "text", "text": "然后呢"},
            ]},
        ],
    }
    req = anthropic_to_chat_request(body)
    assert req.model == "deepseek-v4-pro" and req.max_tokens == 100

    # 工具：只翻译自定义工具；tool_choice any → required
    assert req.extra["tools"] == [{"type": "function", "function": {"name": "get_weather", "description": "查天气", "parameters": {"type": "object"}}}]
    assert req.extra["tool_choice"] == "required"
    # thinking / output_config
    assert req.extra["thinking"] == {"type": "enabled"}
    assert req.extra["reasoning_effort"] == "high"  # medium 归一到 DeepSeek 支持的 high

    sys_msg, user1, assistant, tool_msg, user2 = req.messages
    assert sys_msg == {"role": "system", "content": "系统提示"}
    assert user1 == {"role": "user", "content": "南京天气"}
    # assistant：thinking → reasoning_content；tool_use → tool_calls
    assert assistant["role"] == "assistant" and assistant["content"] == "我来查一下"
    assert assistant["reasoning_content"] == "先查天气"
    assert assistant["tool_calls"] == [{
        "id": "toolu_1", "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city": "南京"}'},
    }]
    # tool_result → role:tool，剩余 text → user
    assert tool_msg == {"role": "tool", "tool_call_id": "toolu_1", "content": "晴 25℃"}
    assert user2 == {"role": "user", "content": "然后呢"}


def test_anthropic_request_conversion_tool_choice_variants_and_reasoning_fallback():
    base = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    tools = [{"name": "t", "input_schema": {"type": "object"}}]

    # any → required；tool → 指定函数；none → none
    assert anthropic_to_chat_request({**base, "tools": tools, "tool_choice": {"type": "any"}}).extra["tool_choice"] == "required"
    assert anthropic_to_chat_request({**base, "tools": tools, "tool_choice": {"type": "tool", "name": "t"}}).extra["tool_choice"] == {
        "type": "function", "function": {"name": "t"},
    }
    assert anthropic_to_chat_request({**base, "tools": tools, "tool_choice": {"type": "none"}}).extra["tool_choice"] == "none"

    # thinking disabled → {"type":"disabled"}; effort 原样透传
    req = anthropic_to_chat_request({**base, "thinking": {"type": "disabled"}, "output_config": {"effort": "low"}})
    assert req.extra["thinking"] == {"type": "disabled"} and req.extra["reasoning_effort"] == "low"

    # 带 tool_use 但没有 thinking 块：补齐空 reasoning_content（DeepSeek 要求）
    msgs = [
        {"role": "user", "content": "查天气"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "t", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
    ]
    req2 = anthropic_to_chat_request({**base, "messages": msgs})
    assert req2.messages[1]["reasoning_content"] == ""
    # 关闭注入开关后不再补字段
    req3 = anthropic_to_chat_request({**base, "messages": msgs}, inject_reasoning_content=False)
    assert "reasoning_content" not in req3.messages[1]


# ================================================================ OpenAI /v1/chat/completions 透传 tool_calls
def test_openai_tools_non_stream_passthrough(client, make_channel, make_key):
    _tools_cls().last_request = None
    make_channel("tools", type_="mock-tools", models=["tool-model"])
    key = make_key()
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "tool-model",
            "messages": [{"role": "user", "content": "请 call_tool"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    msg = choice["message"]
    assert msg["content"] is None
    assert msg["reasoning_content"] == "先思考一下"
    assert msg["tool_calls"] == [{
        "id": "call_abc123", "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city":"南京"}'},
    }]
    assert _tools_cls().last_request.extra["tools"][0]["function"]["name"] == "get_weather"


def test_openai_tools_stream_passthrough(client, make_channel, make_key):
    make_channel("tools", type_="mock-tools", models=["tool-model"])
    key = make_key()
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "tool-model",
            "stream": True,
            "messages": [{"role": "user", "content": "请 call_tool"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
        },
    )
    assert r.status_code == 200
    chunks = [e for e in _parse_sse(r.text) if e != "[DONE]"]
    acc: list[dict] = []
    reasoning = ""
    finish = None
    for c in chunks:
        for ch in c.get("choices") or []:
            delta = ch.get("delta") or {}
            if delta.get("reasoning_content"):
                reasoning += delta["reasoning_content"]
            if delta.get("tool_calls"):
                merge_tool_call_fragments(acc, delta["tool_calls"])
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    assert reasoning == "先思考一下"
    assert finish == "tool_calls"
    assert acc[0]["id"] == "call_abc123"
    assert acc[0]["function"] == {"name": "get_weather", "arguments": '{"city":"南京"}'}


def test_tools_requests_skip_cache(client, make_channel, make_key):
    make_channel("tools", type_="mock-tools", models=["tool-model"])
    key = make_key()
    headers = {"Authorization": f"Bearer {key}"}
    tools_payload = {
        "model": "tool-model",
        "messages": [{"role": "user", "content": "请 call_tool"}],
        "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
    }
    r1 = client.post("/v1/chat/completions", json=tools_payload, headers=headers)
    r2 = client.post("/v1/chat/completions", json=tools_payload, headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert "X-RevGate-Cache" not in r1.headers and "X-RevGate-Cache" not in r2.headers

    # 同一适配器不带 tools 的普通请求仍走缓存
    plain = {"model": "tool-model", "messages": [{"role": "user", "content": "hi"}]}
    p1 = client.post("/v1/chat/completions", json=plain, headers=headers)
    p2 = client.post("/v1/chat/completions", json=plain, headers=headers)
    assert "X-RevGate-Cache" not in p1.headers and p2.headers.get("X-RevGate-Cache") == "hit"
    assert p2.json()["choices"][0]["message"]["content"] == "done: hi"


# ================================================================ Anthropic /v1/messages 工具 + 思考块
def test_anthropic_non_stream_thinking_and_tool_use(client, make_channel, make_key):
    _tools_cls().last_request = None
    make_channel("tools", type_="mock-tools", models=["tool-model"])
    key = make_key()
    r = client.post("/v1/messages", headers={"x-api-key": key}, json=_tools_body(stream=False))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stop_reason"] == "tool_use"
    assert body["usage"] == {"input_tokens": 10, "output_tokens": 5}
    blocks = body["content"]
    assert blocks[0]["type"] == "thinking" and blocks[0]["thinking"] == "先思考一下" and blocks[0]["signature"]
    tool_blocks = [b for b in blocks if b["type"] == "tool_use"]
    assert tool_blocks == [{"type": "tool_use", "id": "call_abc123", "name": "get_weather", "input": {"city": "南京"}}]
    # 只有工具调用、没有正文时不应输出空 text 块
    assert not [b for b in blocks if b["type"] == "text"]

    sent = _tools_cls().last_request
    assert sent.extra["tools"] == [{
        "type": "function",
        "function": {"name": "get_weather", "description": "查询天气",
                     "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}},
    }]
    assert sent.extra["tool_choice"] == "auto"


def test_anthropic_stream_thinking_and_tool_use_events(client, make_channel, make_key):
    make_channel("tools", type_="mock-tools", models=["tool-model"])
    key = make_key()
    r = client.post("/v1/messages", headers={"x-api-key": key}, json=_tools_body(stream=True))
    assert r.status_code == 200
    events = _parse_anthropic_sse(r.text)
    names = [n for n, _ in events]
    assert names[0] == "message_start"
    assert names[-2] == "message_delta" and names[-1] == "message_stop"

    # 内容块顺序：thinking(0) → tool_use(1)
    starts = [d for n, d in events if n == "content_block_start"]
    assert [s["index"] for s in starts] == [0, 1]
    assert starts[0]["content_block"]["type"] == "thinking"
    assert starts[1]["content_block"]["type"] == "tool_use"
    assert starts[1]["content_block"]["id"] == "call_abc123"
    assert starts[1]["content_block"]["name"] == "get_weather"
    assert starts[1]["content_block"]["input"] == {}

    thinking = "".join(
        d["delta"]["thinking"] for n, d in events
        if n == "content_block_delta" and d["index"] == 0 and d["delta"]["type"] == "thinking_delta"
    )
    assert thinking == "先思考一下"
    sigs = [d["delta"]["signature"] for n, d in events if n == "content_block_delta" and d["delta"]["type"] == "signature_delta"]
    assert len(sigs) == 1 and sigs[0]

    partial = "".join(
        d["delta"]["partial_json"] for n, d in events
        if n == "content_block_delta" and d["index"] == 1 and d["delta"]["type"] == "input_json_delta"
    )
    assert json.loads(partial) == {"city": "南京"}

    stops = [d["index"] for n, d in events if n == "content_block_stop"]
    assert stops == [0, 1]
    md = [d for n, d in events if n == "message_delta"][0]
    assert md["delta"]["stop_reason"] == "tool_use"
    assert md["usage"]["output_tokens"] == 5


def test_anthropic_tool_result_roundtrip_with_reasoning_content(client, make_channel, make_key):
    _tools_cls().last_request = None
    make_channel("tools", type_="mock-tools", models=["tool-model"])
    key = make_key()
    body = {
        "model": "tool-model",
        "max_tokens": 128,
        "tools": [{"name": "get_weather", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "南京天气怎么样"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "先思考一下", "signature": "revgate-abc"},
                {"type": "tool_use", "id": "toolu_xyz", "name": "get_weather", "input": {"city": "南京"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_xyz", "content": "晴 25℃"},
                {"type": "text", "text": "总结一下"},
            ]},
        ],
    }
    r = client.post("/v1/messages", headers={"x-api-key": key}, json=body)
    assert r.status_code == 200, r.text
    resp = r.json()
    # 第二轮无工具调用：thinking + text 块
    assert resp["stop_reason"] == "end_turn"
    types = [b["type"] for b in resp["content"]]
    assert types == ["thinking", "text"]
    assert resp["content"][1]["text"] == "done: 总结一下"

    msgs = _tools_cls().last_request.messages
    assert msgs[0] == {"role": "user", "content": "南京天气怎么样"}
    assistant = msgs[1]
    assert assistant["role"] == "assistant" and assistant["content"] is None
    assert assistant["reasoning_content"] == "先思考一下"
    assert assistant["tool_calls"][0]["id"] == "toolu_xyz"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"city": "南京"}
    assert msgs[2] == {"role": "tool", "tool_call_id": "toolu_xyz", "content": "晴 25℃"}
    assert msgs[3] == {"role": "user", "content": "总结一下"}


def test_anthropic_plain_request_still_has_single_text_block(client, make_channel, make_key):
    """回归：未启用思考/工具时，响应形状与 v0.2 一致（纯 text 块，无多余 thinking）。"""
    make_channel("echo")
    key = make_key()
    r = client.post(
        "/v1/messages",
        headers={"x-api-key": key},
        json={"model": "mock-gpt", "max_tokens": 16, "messages": [{"role": "user", "content": "你好"}]},
    )
    assert r.status_code == 200
    assert r.json()["content"] == [{"type": "text", "text": "echo: 你好"}]
    assert r.json()["stop_reason"] == "end_turn"


# ================================================================ DeepSeek 专用适配器
def test_deepseek_adapter_registered_with_defaults():
    cls = get_adapter_class("deepseek")
    assert cls.__name__ == "DeepSeekAdapter" and cls.type_name == "deepseek"

    adapter = DeepSeekAdapter({})
    assert adapter.supported_models() == ["deepseek-flash", "deepseek-v4-pro"]
    assert adapter._base_url() == "https://api.deepseek.com/v1"
    assert DeepSeekAdapter({"base_url": "https://api.deepseek.com"})._base_url() == "https://api.deepseek.com/v1"
    assert DeepSeekAdapter({"base_url": "https://proxy.example.com/v1"})._base_url() == "https://proxy.example.com/v1"

    # 渠道默认 thinking=enabled / effort=high
    req = ChatRequest(model="deepseek-flash", messages=[{"role": "user", "content": "hi"}])
    payload = adapter._build_payload(req)
    assert payload["thinking"] == {"type": "enabled"} and payload["reasoning_effort"] == "high"

    # 请求显式指定时以请求为准
    req2 = ChatRequest(model="deepseek-flash", messages=[{"role": "user", "content": "hi"}],
                       extra={"thinking": {"type": "disabled"}, "reasoning_effort": "low"})
    payload2 = adapter._build_payload(req2)
    assert payload2["thinking"] == {"type": "disabled"} and payload2["reasoning_effort"] == "low"


async def test_deepseek_adapter_stream_with_tools_and_thinking():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["payload"] = json.loads(request.content)
        lines = [
            {"model": "deepseek-flash", "choices": [{"delta": {"role": "assistant", "content": None, "reasoning_content": "想"}}]},
            {"model": "deepseek-flash", "choices": [{"delta": {"reasoning_content": "一想"}}]},
            {"model": "deepseek-flash", "choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_ds_1", "type": "function", "function": {"name": "get_weather", "arguments": ""}}]}}]},
            {"model": "deepseek-flash", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city":"南京"}'}}]}}]},
            {"model": "deepseek-flash", "choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"model": "deepseek-flash", "choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 9, "total_tokens": 29,
                                                                  "prompt_cache_hit_tokens": 8}},
        ]
        body = "\n\n".join(f"data: {json.dumps(x, ensure_ascii=False)}" for x in lines) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    adapter = DeepSeekAdapter({"api_key": "sk-ds", "base_url": "https://api.deepseek.com", "_transport": httpx.MockTransport(handler)})
    req = ChatRequest(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "查南京天气"}],
        stream=True,
        extra={"tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]},
    )
    deltas = [d async for d in adapter.chat(req)]
    assert seen["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-ds"
    assert seen["payload"]["thinking"] == {"type": "enabled"} and seen["payload"]["reasoning_effort"] == "high"
    assert seen["payload"]["stream"] is True and seen["payload"]["tools"][0]["function"]["name"] == "get_weather"

    assert "".join(d.reasoning or "" for d in deltas) == "想一想"
    acc: list[dict] = []
    for d in deltas:
        if d.tool_calls:
            merge_tool_call_fragments(acc, d.tool_calls)
    assert acc == [{"id": "call_ds_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"南京"}'}}]
    assert any(d.finish_reason == "tool_calls" for d in deltas)
    assert deltas[-1].usage["total_tokens"] == 29


async def test_deepseek_adapter_non_stream_json_with_tool_calls():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/json"}, json={
            "model": "deepseek-v4-pro",
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant", "content": None, "reasoning_content": "思考",
                    "tool_calls": [{"id": "call_x", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
                },
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        })

    adapter = DeepSeekAdapter({"api_key": "k", "_transport": httpx.MockTransport(handler)})
    deltas = [d async for d in adapter.chat(ChatRequest(model="deepseek-v4-pro", messages=[{"role": "user", "content": "hi"}]))]
    assert deltas[0].reasoning == "思考" and deltas[0].finish_reason == "tool_calls"
    assert deltas[0].tool_calls[0]["id"] == "call_x" and deltas[0].tool_calls[0]["index"] == 0
    assert deltas[0].usage["total_tokens"] == 3