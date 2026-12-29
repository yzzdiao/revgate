"""内置适配器测试：用 httpx.MockTransport 模拟上游，不访问外网。"""
from __future__ import annotations

import json

import httpx
import pytest

from revgate_core import AdapterError, ChatRequest
from revgate_adapters.mock_echo import MockEchoAdapter
from revgate_adapters.openai_compat import OpenAICompatAdapter
from revgate_adapters.web_session import WebSessionAdapter


def _req(stream=False, model="m"):
    return ChatRequest(model=model, messages=[{"role": "user", "content": "hi"}], stream=stream)


async def _collect(adapter, req):
    return [d async for d in adapter.chat(req)]


def _sse(events: list[dict | str]) -> bytes:
    lines = []
    for e in events:
        lines.append(f"data: {e if isinstance(e, str) else json.dumps(e)}")
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


# ---------------------------------------------------------------- openai-compat
async def test_openai_compat_stream():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        body = json.loads(request.content)
        seen["payload"] = body
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse([
                {"model": "deepseek-chat", "choices": [{"delta": {"role": "assistant", "content": ""}}]},
                {"model": "deepseek-chat", "choices": [{"delta": {"reasoning_content": "think"}}]},
                {"model": "deepseek-chat", "choices": [{"delta": {"content": "你好"}}]},
                {"model": "deepseek-chat", "choices": [{"delta": {}, "finish_reason": "stop"}]},
                {"model": "deepseek-chat", "choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}},
            ]),
        )

    adapter = OpenAICompatAdapter({
        "base_url": "https://upstream.test/v1/",
        "api_key": "sk-test",
        "models": ["deepseek-chat"],
        "_transport": httpx.MockTransport(handler),
    })
    deltas = await _collect(adapter, _req(stream=True, model="deepseek-chat"))
    assert seen["url"] == "https://upstream.test/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-test"
    assert seen["payload"]["stream"] is True and seen["payload"]["model"] == "deepseek-chat"
    assert "".join(d.content or "" for d in deltas) == "你好"
    assert "".join(d.reasoning or "" for d in deltas) == "think"
    assert deltas[-2].finish_reason == "stop"
    assert deltas[-1].usage["total_tokens"] == 3


async def test_openai_compat_non_stream_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "model": "m",
                "choices": [{"message": {"content": "整包返回"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    adapter = OpenAICompatAdapter({"base_url": "https://upstream.test/v1", "api_key": "k", "_transport": httpx.MockTransport(handler)})
    deltas = await _collect(adapter, _req(stream=True))
    assert deltas[0].content == "整包返回" and deltas[0].finish_reason == "stop"


async def test_openai_compat_http_error_raises_adapter_error():
    adapter = OpenAICompatAdapter({
        "base_url": "https://upstream.test/v1",
        "api_key": "k",
        "_transport": httpx.MockTransport(lambda r: httpx.Response(500, text="boom")),
    })
    with pytest.raises(AdapterError, match="HTTP 500"):
        await _collect(adapter, _req(stream=True))


async def test_openai_compat_test_probe():
    ok_adapter = OpenAICompatAdapter({
        "base_url": "https://upstream.test/v1",
        "api_key": "k",
        "_transport": httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []})),
    })
    assert await ok_adapter.test() == (True, "ok")

    bad_adapter = OpenAICompatAdapter({
        "base_url": "https://upstream.test/v1",
        "api_key": "k",
        "_transport": httpx.MockTransport(lambda r: httpx.Response(401, text="unauthorized")),
    })
    ok, msg = await bad_adapter.test()
    assert ok is False and "401" in msg


# ---------------------------------------------------------------- web-session 模板
async def test_web_session_template_parses_sse():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer cookie-token"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse([
                {"choices": [{"delta": {"content": "网"}}]},
                {"choices": [{"delta": {"content": "页"}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]),
        )

    adapter = WebSessionAdapter({
        "base_url": "https://site.test",
        "path": "/api/chat",
        "token": "cookie-token",
        "models": ["web-model"],
        "_transport": httpx.MockTransport(handler),
    })
    deltas = await _collect(adapter, _req(stream=True, model="web-model"))
    assert "".join(d.content or "" for d in deltas) == "网页"
    assert deltas[-1].finish_reason == "stop"


# ---------------------------------------------------------------- mock-echo
async def test_mock_echo_chunks_and_usage():
    adapter = MockEchoAdapter({"models": ["mock-gpt"], "prefix": "echo: "})
    deltas = await _collect(adapter, _req(stream=False, model="mock-gpt"))
    assert "".join(d.content or "" for d in deltas) == "echo: hi"
    assert deltas[-1].finish_reason == "stop"
    assert deltas[-1].usage["total_tokens"] > 0
    assert await adapter.test() == (True, "ok")