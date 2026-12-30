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
