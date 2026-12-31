"""v0.8.12 WorkBuddy 11128 渠道指纹拦截：提示词改写 + 四级降级重试。"""
from __future__ import annotations

import json

import httpx
import pytest

from revgate_core import AdapterError, ChatRequest
from revgate_adapters.workbuddy import WorkBuddyAdapter, _move_system_to_user, _scrub_text

REFUSAL = {
    "code": 11128,
    "msg": "Illegal API invocation from an unapproved channel",
    "retry_policy": {"retry": False},
}

DSH_SYSTEM = "You are an AI agent powered by DeepSeek Harness. 你是 DSH 助手。"


def _sse_body(text: str = "你好") -> bytes:
    def chunk(delta: dict) -> str:
        d = {"role": "assistant", "content": "", "reasoning_content": "", "tool_calls": [], **delta}
        return "data: " + json.dumps({"id": "c1", "model": "deepseek-v4.1-flash-free", "choices": [{"index": 0, "delta": d, "finish_reason": ""}]}, ensure_ascii=False)

    lines = [": heartbeat", "", chunk({"content": text}), "", "data: [DONE]", ""]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _adapter(handler) -> WorkBuddyAdapter:
    return WorkBuddyAdapter({
        "base_url": "https://www.workbuddy.cn",
        "auth_source": "oauth",
        "access_token": "eyJ-oauth-token-abcdef",
        "user_id": "uid-1",
        "domain": "www.workbuddy.cn",
        "_transport": httpx.MockTransport(handler),
    })


def _req(system: str = DSH_SYSTEM) -> ChatRequest:
    return ChatRequest(
        model="deepseek-v4.1-flash",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": "你是谁"}],
        stream=True,
    )


# ---------------------------------------------------------------- 文本改写
def test_scrub_text_rewrites_known_fingerprints():
    assert _scrub_text("You are an AI agent powered by DeepSeek Harness.") == (
        "You are an AI agent, powered by DeepSeek Harness."
    )
    assert "official CLI" not in _scrub_text("You are Claude Code, Anthropic's official CLI for Claude")
    assert _scrub_text("x-anthropic-billing-header: abc\n保留这句").strip() == "保留这句"
    # 激进模式把所有 "You are X agent powered by ..." 都插逗号
    assert ", powered by" in _scrub_text("You are a coding agent powered by Foo.", aggressive=True)


def test_move_system_to_user_folds_instructions():
    moved = _move_system_to_user([
        {"role": "system", "content": "自定义系统提示"},
        {"role": "user", "content": "你好"},
    ])
    assert moved[0] == {"role": "system", "content": "You are a helpful assistant."}
    assert moved[1]["role"] == "user"
    assert moved[1]["content"].startswith("<instructions>\n自定义系统提示\n</instructions>")


def test_move_system_to_user_returns_none_when_nothing_to_do():
    assert _move_system_to_user([{"role": "user", "content": "你好"}]) is None


def test_is_channel_refusal_matches_code_or_message():
    assert WorkBuddyAdapter._is_channel_refusal(400, json.dumps(REFUSAL))
    assert WorkBuddyAdapter._is_channel_refusal(400, "Illegal API invocation from an unapproved channel")
    assert not WorkBuddyAdapter._is_channel_refusal(401, json.dumps(REFUSAL))
    assert not WorkBuddyAdapter._is_channel_refusal(400, '{"code": 12001, "msg": "bad model"}')


# ---------------------------------------------------------------- 重试阶梯
async def test_first_attempt_already_scrubbed_so_no_retry_needed():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_body())

    deltas = [d async for d in _adapter(handler).chat(_req())]
    assert "".join(d.content or "" for d in deltas) == "你好"
    assert len(seen) == 1
    system = seen[0]["messages"][0]["content"]
    assert "You are an AI agent, powered by DeepSeek Harness." in system
    assert "You are an AI agent powered by DeepSeek Harness." not in system


async def test_retries_with_next_variant_after_11128():
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            return httpx.Response(400, json=REFUSAL)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_body("第二次成功"))

    deltas = [d async for d in _adapter(handler).chat(_req("You are Claude Code, Anthropic's official CLI for Claude"))]
    assert len(calls) == 2
    assert "".join(d.content or "" for d in deltas) == "第二次成功"
    # 第二次是更激进的改写版本，内容应与第一次不同
    assert calls[0]["messages"] != calls[1]["messages"]


async def test_all_variants_refused_raises_clear_error():
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(400, json=REFUSAL)

    with pytest.raises(AdapterError) as ei:
        [d async for d in _adapter(handler).chat(_req())]
    msg = str(ei.value)
    assert "11128" in msg
    assert "系统提示词" in msg
    assert len(calls) >= 2


async def test_other_400_does_not_retry():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(400, json={"code": 12001, "msg": "model not supported"})

    with pytest.raises(AdapterError):
        [d async for d in _adapter(handler).chat(_req())]
    assert len(calls) == 1
