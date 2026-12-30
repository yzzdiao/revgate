"""v0.8.1 工具调用模拟：适配器没有 tools 协议时，用提示词模拟补上 function calling。"""
from __future__ import annotations

import json

import pytest

from revgate_core import ChatRequest, Delta
from revgate_core.toolcall import (
    TOOL_CALL_CLOSE,
    TOOL_CALL_OPEN,
    build_emulated_request,
    build_tool_instructions,
    emulate_tool_calls,
    flatten_messages_for_emulation,
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询城市天气",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]


async def _collect(deltas):
    return [d async for d in deltas]


async def _stream(chunks):
    for c in chunks:
        yield Delta(content=c)


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_length_error_retries_with_shorter_prompt():
    """上游回 input_exceeds_limit 时，适配器应自动用更短的 prompt 重试一次。"""
    import httpx

    from revgate_adapters.deepseek_web import DeepSeekWebAdapter

    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/chat_session/create"):
            return httpx.Response(200, json={"code": 0, "data": {"biz_code": 0, "biz_data": {"chat_session": {"id": "s1"}}}})
        if path.endswith("/create_pow_challenge"):
            return httpx.Response(200, json={"code": 0, "data": {"biz_code": 0, "biz_data": {"challenge": {"algorithm": "x", "challenge": "c", "salt": "s", "signature": "sig", "difficulty": 1}}}})
        body = json.loads(request.content.decode())
        calls.append(body)
        if len(body["prompt"]) > 9000:
            return httpx.Response(
                200,
                json={"code": 40003, "msg": "内容超长，请删减后再试 (input_exceeds_limit)"},
                headers={"content-type": "application/json"},
            )
        sse = (
            'event: ready\ndata: {"response_message_id": 1}\n\n'
            'event: update\ndata: {"v": {"response": {"fragments": [{"type": "RESPONSE", "content": "好"}], "accumulated_token_usage": 3}}}\n\n'
            'event: close\ndata: {}\n\n'
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    adapter = DeepSeekWebAdapter(
        {
            "user_token": "tok",
            "pow_wasm": "/nonexistent/sha3_wasm_bg.wasm",
            "_pow_solver": lambda challenge: 1,
            "_transport": httpx.MockTransport(handler),
            # 先按大上限原样发（模拟「客户端请求本身超长」），上游报超长后再自动降级重试
            "max_prompt_chars": 10**7,
        }
    )
    huge = "System:\n" + ("很长" * 5000) + "\n\nUser:\n现在几点"
    req = ChatRequest(model="web-deepseek", messages=[{"role": "user", "content": huge}])

    got = [d async for d in adapter.chat(req)]
    contents = "".join(d.content or "" for d in got)
    assert contents == "好"
    assert len(calls) >= 2
    assert len(calls[-1]["prompt"]) < len(calls[0]["prompt"])
    assert len(calls[-1]["prompt"]) <= 9000  # 降级重试确实用了压缩版 prompt


async def test_parser_handles_marker_split_across_chunks():
    chunks = ["你好", "<tool_", 'call>{"name": "get_weather",', ' "arguments": {"city": "南京"}}', TOOL_CALL_CLOSE]
    out = await _collect(emulate_tool_calls(_stream(chunks)))

    text = "".join(d.content or "" for d in out if d.content)
    assert text == "你好"
    calls = [tc for d in out if d.tool_calls for tc in d.tool_calls]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "get_weather"
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "南京"}
    assert out[-1].finish_reason == "tool_calls"


@pytest.mark.asyncio
async def test_parser_passes_plain_text_through_and_keeps_finish_reason():
    async def plain():
        yield Delta(content="普通")
        yield Delta(content="回答")
        yield Delta(finish_reason="stop", usage={"total_tokens": 3})

    out = await _collect(emulate_tool_calls(plain()))
    assert "".join(d.content or "" for d in out if d.content) == "普通回答"
    assert out[-1].finish_reason == "stop"
    assert out[-1].usage == {"total_tokens": 3}


@pytest.mark.asyncio
async def test_parser_tolerates_missing_closing_tag():
    out = await _collect(emulate_tool_calls(_stream(['<tool_call>{"name":"get_weather","arguments":{"city":"南京"}}'])))
    calls = [tc for d in out if d.tool_calls for tc in d.tool_calls]
    assert calls and calls[0]["function"]["name"] == "get_weather"


@pytest.mark.asyncio
async def test_parser_keeps_unparsable_block_as_text():
    out = await _collect(emulate_tool_calls(_stream(["<tool_call>不是 JSON</tool_call>"])))
    assert "".join(d.content or "" for d in out if d.content) == "<tool_call>不是 JSON</tool_call>"


def test_compact_tool_instructions_shrink_size():
    """紧凑模式：只写函数签名 + 截断描述，体积应远小于完整 JSON Schema。"""
    big_tools = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{i}",
                "description": "很长的工具说明" * 40,
                "parameters": {
                    "type": "object",
                    "properties": {f"p{j}": {"type": "string", "description": "d" * 100} for j in range(20)},
                    "required": ["p0"],
                },
            },
        }
        for i in range(30)
    ]
    compact = build_tool_instructions(big_tools, None, compact=True)
    full = build_tool_instructions(big_tools, None, compact=False, max_chars=10**9)
    assert len(compact) < 12000  # 有总预算
    assert len(compact) * 3 < len(full)
    assert "tool_0(p0:string, p1?:string" in compact
    tight = build_tool_instructions(big_tools, None, compact=True, max_chars=1500)
    assert "省略" in tight  # 超出预算的工具只留名字

    # tool_choice=required / 指定函数都会写进提示
    assert "本轮必须调用一个工具" in build_tool_instructions(TOOLS, None, "required")
    assert "只能调用工具 get_weather" in build_tool_instructions(
        TOOLS, None, {"type": "function", "function": {"name": "get_weather"}}
    )
    assert build_tool_instructions(TOOLS, None, "none") == ""


def test_shrink_prompt_keeps_system_and_recent_turns():
    from revgate_adapters.deepseek_web import shrink_prompt

    long_prompt = "System:\n你是助手\n\n" + "\n\n".join(f"User:\n第{i}问" for i in range(2000))
    shrunk = shrink_prompt(long_prompt, 2000)
    assert len(shrunk) <= 2000
    assert shrunk.startswith("System:")
    assert "省略" in shrunk
    assert "第1999问" in shrunk  # 最近的上下文保留
    assert shrink_prompt("短内容", 1000) == "短内容"


@pytest.mark.asyncio
async def test_token_expired_turns_into_actionable_error():
    import httpx

    from revgate_adapters.deepseek_web import DeepSeekWebAdapter
    from revgate_core.adapter import AdapterError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"code": 40003, "msg": "INVALID_TOKEN", "data": None}
        )

    adapter = DeepSeekWebAdapter(
        {
            "user_token": "tok",
            "pow_wasm": "/nonexistent/sha3_wasm_bg.wasm",
            "_pow_solver": lambda challenge: 1,
            "_transport": httpx.MockTransport(handler),
        }
    )
    req = ChatRequest(model="web-deepseek", messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(AdapterError) as ei:
        async for _ in adapter.chat(req):
            pass
    assert "重新扫码登录" in str(ei.value)


def test_unhealthy_channel_reason_surfaces_in_error():
    from types import SimpleNamespace

    from revgate_core.service import GatewayService

    ch = SimpleNamespace(
        name="deepseek-杨宗保",
        healthy=False,
        enabled=True,
        models='["deepseek-chat"]',
        model_mapping="{}",
        last_error="deepseek-web 渠道账号已在 DeepSeek 侧登出（userToken 失效）",
        owner_id=1,
    )
    hint = GatewayService._unhealthy_hint([ch], "deepseek-chat", None)
    assert "deepseek-杨宗保" in hint and "重新扫码登录" in hint


def test_auth_error_gets_actionable_hint():
    from revgate_adapters.deepseek_web import TOKEN_EXPIRED_HINT, is_auth_error

    assert is_auth_error("code=40003 msg=INVALID_TOKEN")
    assert is_auth_error("Authorization Failed")
    assert not is_auth_error("内容超长 (input_exceeds_limit)")
    assert "重新扫码登录" in TOKEN_EXPIRED_HINT


def test_length_error_is_not_channel_failure():
    from revgate_core.service import is_client_side_error

    assert is_client_side_error("deepseek-web 上游错误: 内容超长，请删减后再试 (input_exceeds_limit)")
    assert is_client_side_error("This model's maximum context length is 65536 tokens")
    assert not is_client_side_error("HTTP 401 userToken 无效")


def test_build_instructions_and_flatten_tool_messages():
    text = build_tool_instructions(TOOLS, None)
    assert "get_weather" in text and TOOL_CALL_OPEN in text

    flattened = flatten_messages_for_emulation(
        [
            {"role": "user", "content": "南京天气"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"南京"}'}}],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "get_weather", "content": "晴 12℃"},
            {"role": "user", "content": "那明天呢"},
        ]
    )
    assert flattened[0] == {"role": "user", "content": "南京天气"}
    assert "get_weather" in flattened[1]["content"]
    assert "晴 12℃" in flattened[2]["content"]
    assert flattened[3]["content"] == "那明天呢"

    req = ChatRequest(model="emu-model", messages=[{"role": "user", "content": "hi"}], extra={"tools": TOOLS})
    built = build_emulated_request(req)
    assert built.messages[0]["role"] == "system" and "get_weather" in built.messages[0]["content"]
    assert "tools" not in built.extra


def test_tool_round_continues_same_upstream_session():
    """工具回合（客户端回传工具结果）要续用同一个上游会话，不能每轮新建。"""
    from revgate_adapters.session import ConversationStore

    store = ConversationStore()
    plan = store.plan_turn([{"role": "user", "content": "南京天气"}])
    store.commit(plan, remote_session_id="remote-x", parent_message_id="m1", assistant_text="")

    cont = store.plan_turn(
        [
            {"role": "user", "content": "南京天气"},
            {"role": "assistant", "content": "[已调用工具 get_weather，参数 {\"city\":\"南京\"}]"},
            {"role": "user", "content": "[工具 get_weather 返回结果]\n晴 12℃"},
        ],
        prefer_continue=True,
    )
    assert not cont.is_new_remote_session
    assert cont.record.remote_session_id == "remote-x"
    assert "晴 12℃" in cont.prompt


def test_build_emulated_request_marks_tool_continuation():
    req = ChatRequest(
        model="m",
        messages=[
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "f", "content": "ok"},
        ],
        extra={"tools": TOOLS},
    )
    built = build_emulated_request(req)
    assert built.extra.get("_tool_continuation") is True
    plain = build_emulated_request(ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}], extra={"tools": TOOLS}))
    assert "_tool_continuation" not in plain.extra


def test_gateway_emulates_tool_calls_end_to_end(client, make_channel, make_key):
    make_channel("emu", type_="mock-emu", models=["emu-model"])
    key = make_key("emu-key")
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "emu-model",
            "messages": [{"role": "user", "content": "南京今天天气"}],
            "tools": TOOLS,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["type"] == "function"
    assert call["function"]["name"] == "get_weather"
    assert json.loads(call["function"]["arguments"]) == {"city": "南京"}

    from revgate_core import get_adapter_class

    seen = get_adapter_class("mock-emu").last_request
    assert seen is not None
    assert "工具调用协议" in (seen.messages[0].get("content") or "")


def test_gateway_emulates_tool_calls_in_stream(client, make_channel, make_key):
    make_channel("emu2", type_="mock-emu", models=["emu-model"])
    key = make_key("emu-key-2")
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "emu-model",
            "messages": [{"role": "user", "content": "南京今天天气"}],
            "tools": TOOLS,
            "stream": True,
        },
    ) as resp:
        assert resp.status_code == 200
        raw = "".join(resp.iter_text())
    assert '"tool_calls"' in raw
    assert "get_weather" in raw
    assert '"finish_reason": "tool_calls"' in raw or '"finish_reason":"tool_calls"' in raw


def test_channel_can_disable_tool_emulation(client, make_channel, make_key):
    make_channel("emu-off", type_="mock-emu", models=["emu-off-model"], config={"models": ["emu-off-model"], "tool_emulation": False})
    key = make_key("emu-off-key")
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "emu-off-model", "messages": [{"role": "user", "content": "hi"}], "tools": TOOLS},
    )
    assert r.status_code == 503
    assert "工具调用" in r.text
