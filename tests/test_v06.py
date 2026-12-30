"""v0.5.1 回归：DeepSeek 网页版真实事件流（event: update_session + fragments 整表快照）不再丢正文 / 不重复吐思考。"""
from __future__ import annotations

import json
from typing import Any

import httpx

from revgate_core import ChatRequest
from revgate_adapters.deepseek_web import DeepSeekWebAdapter, _StreamState, process_update


# 2026-12-30 在 chat.deepseek.com 抓到的真实思考模式事件序列（节选，字段原样）
REAL_CAPTURE = [
    {"v": {"response": {"message_id": 2, "status": "WIP", "accumulated_token_usage": 0, "fragments": [
        {"id": 2, "type": "THINK", "content": "我们需要"},
    ]}}},
    {"p": "response/fragments/-1/content", "o": "APPEND", "v": "回答"},
    {"v": "数字"},
    {"v": "。"},
    {"p": "response/fragments/-1/elapsed_secs", "o": "SET", "v": 0.395},
    {"p": "response/fragments", "v": [
        {"id": 2, "type": "THINK", "content": "我们需要回答数字。"},
        {"id": 3, "type": "RESPONSE", "content": "2"},
    ]},
    {"p": "response", "o": "BATCH", "v": [
        {"p": "accumulated_token_usage", "v": 69},
        {"p": "quasi_status", "v": "FINISHED"},
    ]},
    {"p": "response/status", "o": "SET", "v": "FINISHED"},
    {"updated_at": 1798615898.9369779},
]


def test_process_update_real_capture_no_dup_and_emits_content():
    st = _StreamState()
    reasoning, content = "", ""
    for ev in REAL_CAPTURE:
        for d in process_update(ev, st):
            reasoning += d.reasoning or ""
            content += d.content or ""
    # 思考流不重复（整表快照里的 THINK 全文已流式吐过，只补增量）
    assert reasoning == "我们需要回答数字。"
    # 正文来自 fragments 整表快照里新出现的 RESPONSE 片段
    assert content == "2"
    assert st.current == "output"
    assert st.tokens == 69
    assert st.status == "FINISHED"
    # 之后的无 p/o 裸字符串应继续落入正文通道
    more = process_update({"v": "！"}, st)
    assert len(more) == 1 and more[0].content == "！"


def test_process_update_snapshot_with_full_response_arrives_in_one_shot():
    # 非流式/short 回答：首包快照里 RESPONSE 片段就带全文（无需增量事件）
    st = _StreamState()
    deltas = process_update({"v": {"response": {"message_id": 7, "fragments": [
        {"id": 1, "type": "RESPONSE", "content": "你好"},
    ], "accumulated_token_usage": 3}}}, st)
    assert [d.content for d in deltas] == ["你好"]
    assert st.current == "output" and st.tokens == 3


def _real_stream_body() -> bytes:
    blocks: list[str] = ["event: ready\ndata: " + json.dumps({"request_message_id": 1, "response_message_id": 2})]
    for ev in REAL_CAPTURE[:2] + REAL_CAPTURE[5:8]:
        blocks.append("event: update_session\ndata: " + json.dumps(ev, ensure_ascii=False))
    blocks.append("event: title\ndata: " + json.dumps({"content": "简单算术"}, ensure_ascii=False))
    blocks.append("event: close\ndata: " + json.dumps({"click_behavior": "none"}))
    return ("\n\n".join(blocks) + "\n\n").encode()


def _transport(record: dict[str, Any]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v0/chat_session/create":
            return httpx.Response(200, json={"code": 0, "data": {"biz_data": {"chat_session": {"id": "sess-real"}}}})
        if path == "/api/v0/chat/create_pow_challenge":
            return httpx.Response(200, json={"code": 0, "data": {"biz_data": {"challenge": {
                "algorithm": "DeepSeekHashV1", "challenge": "ab" * 32, "salt": "s", "signature": "g",
                "difficulty": 144000, "expire_at": 1700000000000, "target_path": "/api/v0/chat/completion",
            }}}})
        if path == "/api/v0/chat/completion":
            record["body"] = json.loads(request.content)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_real_stream_body())
        return httpx.Response(404, json={"code": 404})

    return httpx.MockTransport(handler)


async def test_deepseek_web_handles_update_session_events_end_to_end():
    record: dict[str, Any] = {}
    adapter = DeepSeekWebAdapter({
        "user_token": "tok",
        "pow_wasm": "/nonexistent.wasm",
        "_pow_solver": lambda ch: 86022,
        "_transport": _transport(record),
    })
    req = ChatRequest(model="web-deepseek-think", messages=[{"role": "user", "content": "1+1等于几？只回答数字"}])
    deltas = [d async for d in adapter.chat(req)]
    assert "".join(d.reasoning or "" for d in deltas) == "我们需要回答数字。"
    assert "".join(d.content or "" for d in deltas) == "2"
    assert deltas[-1].finish_reason == "stop"
    assert deltas[-1].usage == {"prompt_tokens": 0, "completion_tokens": 69, "total_tokens": 69}
    assert record["body"]["thinking_enabled"] is True

# ---- v0.5.1 加固：HTTP 200 假成功 / 业务错误包 / 空流 不再被当成正常回复 ----

def _transport_stream(body: bytes, ctype: str = "text/event-stream", completion_json: dict | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v0/chat_session/create":
            return httpx.Response(200, json={"code": 0, "data": {"biz_data": {"chat_session": {"id": "sess-x"}}}})
        if path == "/api/v0/chat/create_pow_challenge":
            return httpx.Response(200, json={"code": 0, "data": {"biz_data": {"challenge": {
                "algorithm": "DeepSeekHashV1", "challenge": "ab" * 32, "salt": "s", "signature": "g",
                "difficulty": 144000, "expire_at": 1700000000000, "target_path": "/api/v0/chat/completion",
            }}}})
        if path == "/api/v0/chat/completion":
            if completion_json is not None:
                return httpx.Response(200, headers={"content-type": ctype}, json=completion_json)
            return httpx.Response(200, headers={"content-type": ctype}, content=body)
        return httpx.Response(404, json={"code": 404})
    return httpx.MockTransport(handler)


def _web_adapter(transport: httpx.MockTransport) -> DeepSeekWebAdapter:
    return DeepSeekWebAdapter({
        "user_token": "tok", "pow_wasm": "/nonexistent.wasm",
        "_pow_solver": lambda ch: 86022, "_transport": transport,
    })


def _make_req() -> ChatRequest:
    return ChatRequest(model="web-deepseek-think", messages=[{"role": "user", "content": "hi"}])


async def test_sse_error_object_raises_adapter_error():
    import pytest
    from revgate_adapters.deepseek_web import AdapterError
    body = ("event: ready\ndata: " + json.dumps({"request_message_id": 1}) + "\n\n"
            + "event: update_session\ndata: " + json.dumps({"v": {"type": "error", "content": "版本过低", "finish_reason": "version"}}, ensure_ascii=False) + "\n\n"
            + 'event: close\ndata: {"click_behavior":"none"}\n\n').encode()
    with pytest.raises(AdapterError) as ei:
        [d async for d in _web_adapter(_transport_stream(body)).chat(_make_req())]
    assert "版本过低" in str(ei.value)


async def test_sse_empty_stream_raises_adapter_error():
    import pytest
    from revgate_adapters.deepseek_web import AdapterError
    body = ('event: ready\ndata: {"request_message_id":1}\n\n'
            'event: close\ndata: {"click_behavior":"none"}\n\n').encode()
    with pytest.raises(AdapterError) as ei:
        [d async for d in _web_adapter(_transport_stream(body)).chat(_make_req())]
    assert "空响应" in str(ei.value)


async def test_json_200_invalid_token_raises_adapter_error():
    import pytest
    from revgate_adapters.deepseek_web import AdapterError
    t = _transport_stream(b"", ctype="application/json",
                          completion_json={"code": 40003, "msg": "INVALID_TOKEN", "toast": "登录信息已失效，请重新登录"})
    with pytest.raises(AdapterError) as ei:
        [d async for d in _web_adapter(t).chat(_make_req())]
    assert "40003" in str(ei.value) and "INVALID_TOKEN" in str(ei.value)


def test_extract_sse_error_shapes():
    from revgate_adapters.deepseek_web import extract_sse_error
    assert extract_sse_error({"type": "error", "content": "x", "finish_reason": "f"})
    assert extract_sse_error({"v": {"type": "error", "content": "x", "finish_reason": "f"}})
    assert extract_sse_error({"code": 40003, "msg": "INVALID_TOKEN"})
    assert extract_sse_error({"p": "response/status", "o": "SET", "v": "FINISHED"}) is None
    assert extract_sse_error({"code": 0}) is None
