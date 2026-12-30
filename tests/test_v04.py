"""v0.4 新能力测试：适配器能力声明、channel.model_mapping、balanced 调度、deepseek-web（会话复用 + SSE 解析）。"""
from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from revgate_core import (
    Adapter,
    ChatRequest,
    Delta,
    get_adapter_class,
    register_adapter,
)
from revgate_core.balancer import Balancer
from revgate_adapters.deepseek_web import DeepSeekWebAdapter, process_update, _StreamState
from revgate_adapters.session import ConversationStore, flatten_messages


@register_adapter
class MockCaptureAdapter(Adapter):
    """测试用：回显「渠道 tag:收到的 model」，用来验证 model_mapping 改写与 balanced 轮转落到哪个渠道。"""

    type_name = "mock-capture"
    description = "记录落到哪个渠道（仅测试）"
    config_template = {"models": ["capture-model"], "tag": "A"}

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["capture-model"])

    async def test(self) -> tuple[bool, str]:
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        tag = str(self.config.get("tag", "?"))
        yield Delta(content=f"{tag}:{req.model}")
        yield Delta(finish_reason="stop", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})


# ---------------------------------------------------------------- 能力声明
def test_adapter_list_exposes_capabilities_and_comment(client, admin_headers):
    r = client.get("/admin/api/adapters", headers=admin_headers)
    assert r.status_code == 200
    items = {i["type"]: i for i in r.json()["items"]}
    assert "deepseek-web" in items
    web = items["deepseek-web"]
    assert web["capabilities"] == {
        "function_call": False,
        "emulated_function_call": True,  # v0.8.1：网页版可用提示词模拟工具调用
        "stream": True,
        "multi_round": True,
        "supported_path": "/v1/chat/completions",
    }
    assert web["config_comment"]
    assert items["deepseek"]["capabilities"]["function_call"] is True
    assert items["web-session"]["capabilities"]["function_call"] is False
    assert items["mock-echo"]["capabilities"]["function_call"] is False


def test_adapter_detail_endpoint(client, admin_headers):
    r = client.get("/admin/api/adapters/deepseek-web", headers=admin_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "deepseek-web"
    assert "user_token" in body["config_template"]
    assert client.get("/admin/api/adapters/nope", headers=admin_headers).status_code == 404


# ---------------------------------------------------------------- model_mapping
def test_model_mapping_rewrites_upstream_model_and_lists_alias(client, admin_headers, make_key):
    key = make_key()
    r = client.post(
        "/admin/api/channels",
        json={
            "name": "cap",
            "type": "mock-capture",
            "models": ["capture-model"],
            "model_mapping": {"gpt-4o": "capture-model"},
            "config": {"tag": "A"},
        },
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    ch = r.json()
    assert ch["model_mapping"] == {"gpt-4o": "capture-model"}

    # PATCH 更新映射
    r2 = client.patch(
        f"/admin/api/channels/{ch['id']}",
        json={"model_mapping": {"gpt-4o": "capture-model", "gpt-4o-mini": "capture-model"}},
        headers=admin_headers,
    )
    assert r2.json()["model_mapping"]["gpt-4o-mini"] == "capture-model"

    models = {m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
    assert {"capture-model", "gpt-4o", "gpt-4o-mini"} <= models

    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 适配器收到的 model 已被改写为 capture-model；对外返回仍是客户端请求的 gpt-4o
    assert body["choices"][0]["message"]["content"] == "A:capture-model"
    assert body["model"] == "gpt-4o"

    logs = client.get("/admin/api/logs", headers=admin_headers).json()["items"]
    assert logs[0]["model"] == "gpt-4o"


# ---------------------------------------------------------------- 能力过滤
def test_tools_request_skips_capability_less_channel(client, admin_headers, make_key):
    key = make_key()
    client.post(
        "/admin/api/channels",
        json={"name": "echo-only", "type": "mock-echo", "models": ["cap-model"]},
        headers=admin_headers,
    )
    h = {"Authorization": f"Bearer {key}"}
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]

    # mock-echo 声明不支持 function_call：纯文本请求能走，带 tools 的请求被过滤 → 503 no_channel
    ok = client.post("/v1/chat/completions", json={"model": "cap-model", "messages": [{"role": "user", "content": "hi"}]}, headers=h)
    assert ok.status_code == 200
    bad = client.post(
        "/v1/chat/completions",
        json={"model": "cap-model", "messages": [{"role": "user", "content": "请 call_tool"}], "tools": tools},
        headers=h,
    )
    assert bad.status_code == 503
    assert bad.json()["error"]["code"] == "no_channel"
    assert "function call" in bad.json()["error"]["message"]

    # 补一个支持 function_call 的渠道后，同样的 tools 请求就能落到它上面
    client.post(
        "/admin/api/channels",
        json={"name": "tools-chan", "type": "mock-tools", "models": ["cap-model"]},
        headers=admin_headers,
    )
    good = client.post(
        "/v1/chat/completions",
        json={"model": "cap-model", "messages": [{"role": "user", "content": "请 call_tool"}], "tools": tools},
        headers=h,
    )
    assert good.status_code == 200
    msg = good.json()["choices"][0]["message"]
    assert msg["tool_calls"][0]["function"]["name"] == "get_weather"


# ---------------------------------------------------------------- 调度策略
def test_balanced_strategy_alternates_between_idle_channels(client, admin_headers, make_key):
    key = make_key()
    for tag in ("A", "B"):
        r = client.post(
            "/admin/api/channels",
            json={"name": f"bal-{tag}", "type": "mock-capture", "models": ["bal-model"], "config": {"tag": tag}},
            headers=admin_headers,
        )
        assert r.status_code == 200, r.text
    h = {"Authorization": f"Bearer {key}"}
    got = []
    for i in range(6):
        r = client.post("/v1/chat/completions", json={"model": "bal-model", "messages": [{"role": "user", "content": f"q{i}"}]}, headers=h)
        assert r.status_code == 200, r.text
        got.append(r.json()["choices"][0]["message"]["content"].split(":")[0])
    # balanced：从未用过的优先，刚用过的排后面 → 严格交替
    assert got == ["A", "B", "A", "B", "A", "B"]


def test_balanced_penalizes_inflight_requests():
    class C:
        def __init__(self, id_, priority=10):
            self.id = id_
            self.priority = priority
            self.weight = 1
            self.enabled = True
            self.healthy = True
            self.models = '["m"]'
            self.model_mapping = "{}"

    b = Balancer()
    c1, c2 = C(1), C(2)
    # 两个都空闲但都用过：2 更新，所以先选 1
    b.mark_used(1, now=100.0)
    b.mark_used(2, now=200.0)
    order = b.candidates([c1, c2], "m", strategy="balanced", inflight={}, now=300.0)
    assert [c.id for c in order] == [1, 2]
    # 1 有 1 个在途请求：last_used 100 + 5 秒惩罚 = 105 仍小于 200 → 仍选 1；若 2 也有在途则重新比较
    order2 = b.candidates([c1, c2], "m", strategy="balanced", inflight={1: 1}, now=300.0)
    assert [c.id for c in order2] == [1, 2]
    order3 = b.candidates([c1, c2], "m", strategy="balanced", inflight={1: 25}, now=300.0)
    assert [c.id for c in order3] == [2, 1]  # 1 很忙（100+125 > 200）→ 让给 2


def test_priority_strategy_still_supports_weights():
    class C:
        def __init__(self, id_, weight):
            self.id = id_
            self.priority = 1
            self.weight = weight
            self.enabled = True
            self.healthy = True
            self.models = '["m"]'
            self.model_mapping = "{}"

    b = Balancer()
    c1, c2 = C(1, 3), C(2, 1)
    firsts = [b.candidates([c1, c2], "m", strategy="priority")[0].id for _ in range(8)]
    assert firsts.count(1) == 6 and firsts.count(2) == 2


# ---------------------------------------------------------------- 会话规划（纯逻辑）
def test_conversation_store_plan_reuse_and_reset():
    store = ConversationStore(max_sessions=2)
    m1 = [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "第一问"}]
    plan1 = store.plan_turn(m1)
    assert plan1.reuse is False and plan1.is_new_remote_session is True
    assert "System:\n你是助手" in plan1.prompt and "User:\n第一问" in plan1.prompt
    store.commit(plan1, remote_session_id="s1", parent_message_id=11, assistant_text="第一答")

    m2 = m1 + [{"role": "assistant", "content": "第一答"}, {"role": "user", "content": "第二问"}]
    plan2 = store.plan_turn(m2)
    assert plan2.reuse is True
    assert plan2.prompt == "第二问"
    assert plan2.record.remote_session_id == "s1" and plan2.record.parent_message_id == 11

    # 客户端改写了上一轮 assistant 内容（不是同一分支）→ 不复用，新建会话
    m3 = m1 + [{"role": "assistant", "content": "被篡改的答复"}, {"role": "user", "content": "第二问"}]
    plan3 = store.plan_turn(m3)
    assert plan3.reuse is False and plan3.is_new_remote_session is True

    # 换了首条 user（新话题）→ 不会命中旧记录
    m4 = [{"role": "user", "content": "全新话题"}]
    assert store.plan_turn(m4).reuse is False


def test_flatten_messages_handles_content_lists():
    text = flatten_messages([
        {"role": "user", "content": [{"type": "text", "text": "看图"}]},
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": "继续"},
    ])
    assert "User:\n看图" in text and "Assistant:\n好的" in text and text.rstrip().endswith("User:\n继续")


# ---------------------------------------------------------------- deepseek-web 适配器
def _sse(blocks: list[tuple[str | None, dict | str]]) -> bytes:
    parts = []
    for ev, data in blocks:
        lines = []
        if ev:
            lines.append(f"event: {ev}")
        lines.append(f"data: {data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)}")
        parts.append("\n".join(lines))
    return ("\n\n".join(parts) + "\n\n").encode()


def _web_transport(record: dict):
    """模拟 chat.deepseek.com 的三个接口；record 收集请求体与调用次数。"""
    record.setdefault("sessions", 0)
    record.setdefault("completions", [])

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v0/chat_session/create":
            record["sessions"] += 1
            sid = f"sess-{record['sessions']}"
            return httpx.Response(200, json={"code": 0, "data": {"biz_code": 0, "biz_data": {"chat_session": {"id": sid}}}})
        if path == "/api/v0/chat/create_pow_challenge":
            record["pow_target"] = json.loads(request.content)
            return httpx.Response(200, json={"code": 0, "data": {"biz_code": 0, "biz_data": {"challenge": {
                "algorithm": "DeepSeekHashV1", "challenge": "ab" * 32, "salt": "salt-x", "signature": "sig-y",
                "difficulty": 144000, "expire_at": 1700000000000, "target_path": "/api/v0/chat/completion",
            }}}})
        if path == "/api/v0/chat/completion":
            record["completions"].append({
                "payload": json.loads(request.content),
                "headers": dict(request.headers),
            })
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse([
                    ("ready", {"request_message_id": 1, "response_message_id": 222}),
                    ("update", {"p": "response/fragments", "o": "APPEND", "v": [{"type": "THINK", "content": "想一想"}]}),
                    ("update", {"p": "response/fragments/-1/content", "o": "APPEND", "v": "再想"}),
                    ("update", {"p": "response/fragments", "o": "APPEND", "v": [{"type": "RESPONSE", "content": "你好"}]}),
                    ("update", {"p": "response/fragments/-1/content", "o": "APPEND", "v": "世界"}),
                    ("update", {"v": {"response": {"accumulated_token_usage": 12}}}),
                    ("close", {}),
                ]),
            )
        return httpx.Response(404, json={"code": 404, "msg": "not found"})

    return httpx.MockTransport(handler)


async def _collect(adapter, req):
    return [d async for d in adapter.chat(req)]


def _web_adapter(record, **extra) -> DeepSeekWebAdapter:
    cfg: dict[str, Any] = {
        "user_token": "tok-123",
        "pow_wasm": "/nonexistent/sha3_wasm_bg.wasm",
        "_pow_solver": lambda challenge: 86022,
        "_transport": _web_transport(record),
    }
    cfg.update(extra)
    return DeepSeekWebAdapter(cfg)


async def test_deepseek_web_streams_reasoning_and_content_and_reuses_session():
    record: dict = {}
    adapter = _web_adapter(record, sticky_single_turn=False)

    # 第 1 轮：新建会话，完整历史拼成 prompt，无 parent_message_id；默认 web-deepseek 不开思考
    req1 = ChatRequest(model="web-deepseek", messages=[{"role": "user", "content": "第一问"}])
    deltas1 = await _collect(adapter, req1)
    assert "".join(d.reasoning or "" for d in deltas1) == "想一想再想"
    assert "".join(d.content or "" for d in deltas1) == "你好世界"
    assert deltas1[-1].finish_reason == "stop"
    assert deltas1[-1].usage == {"prompt_tokens": 0, "completion_tokens": 12, "total_tokens": 12}

    assert record["sessions"] == 1
    assert record["pow_target"] == {"target_path": "/api/v0/chat/completion"}
    c1 = record["completions"][0]
    assert c1["payload"]["chat_session_id"] == "sess-1"
    assert c1["payload"]["parent_message_id"] is None
    assert c1["payload"]["prompt"] == "User:\n第一问"
    assert c1["payload"]["thinking_enabled"] is False and c1["payload"]["search_enabled"] is False
    assert c1["payload"]["model_type"] == "default"
    # 鉴权与 PoW 头
    assert c1["headers"]["authorization"] == "Bearer tok-123"
    assert c1["headers"]["x-client-platform"] == "web"
    pow_b64 = c1["headers"]["x-ds-pow-response"]
    pow_json = json.loads(base64.b64decode(pow_b64))
    assert pow_json == {
        "algorithm": "DeepSeekHashV1", "challenge": "ab" * 32, "salt": "salt-x",
        "answer": 86022, "signature": "sig-y", "target_path": "/api/v0/chat/completion",
    }

    # 第 2 轮：客户端回放上轮 assistant（"你好世界"）+ 新问题 → 复用 sess-1，只发增量，parent=222；web-deepseek-think 开思考
    req2 = ChatRequest(
        model="web-deepseek-think",
        messages=[
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "你好世界"},
            {"role": "user", "content": "第二问"},
        ],
    )
    deltas2 = await _collect(adapter, req2)
    assert "".join(d.content or "" for d in deltas2) == "你好世界"
    assert record["sessions"] == 1  # 没有新建会话
    c2 = record["completions"][1]
    assert c2["payload"]["chat_session_id"] == "sess-1"
    assert c2["payload"]["parent_message_id"] == 222
    assert c2["payload"]["prompt"] == "第二问"
    assert c2["payload"]["thinking_enabled"] is True

    # 第 3 轮：换话题（首条 user 变了）→ 新建会话 sess-2（本用例关闭粘性单轮模式）
    req3 = ChatRequest(model="web-deepseek-search", messages=[{"role": "user", "content": "新话题"}])
    await _collect(adapter, req3)
    assert record["sessions"] == 2
    c3 = record["completions"][2]
    assert c3["payload"]["chat_session_id"] == "sess-2"
    assert c3["payload"]["search_enabled"] is True and c3["payload"]["thinking_enabled"] is False


async def test_deepseek_web_upstream_error_is_adapter_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "msg": "unauthorized"})

    adapter = DeepSeekWebAdapter({
        "user_token": "bad", "_pow_solver": lambda c: 1, "_transport": httpx.MockTransport(handler),
    })
    with pytest.raises(Exception) as ei:
        await _collect(adapter, ChatRequest(model="web-deepseek", messages=[{"role": "user", "content": "hi"}]))
    err = ei.value
    assert err.__class__.__name__ == "AdapterError"
    assert "401" in str(err)


async def test_deepseek_web_test_uses_session_create():
    # v0.7.3 起心跳改用 create_pow_challenge，不创建 chat_session（避免网页端多出空对话）
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v0/chat/create_pow_challenge"
        assert request.headers["authorization"] == "Bearer good"
        return httpx.Response(200, json={"code": 0, "data": {"biz_code": 0, "biz_data": {"challenge": {"algorithm": "x", "challenge": "c", "salt": "s", "signature": "sig", "difficulty": 1}}}})

    adapter = DeepSeekWebAdapter({"user_token": "good", "_transport": httpx.MockTransport(ok_handler)})
    assert await adapter.test() == (True, "ok")

    def bad_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "msg": "unauthorized"})

    bad = DeepSeekWebAdapter({"user_token": "bad", "_transport": httpx.MockTransport(bad_handler)})
    ok, msg = await bad.test()
    assert ok is False and "401" in msg


def test_process_update_fragment_snapshot_and_batch_tokens():
    st = _StreamState()
    d1 = process_update({"v": {"response": {"fragments": [
        {"type": "THINK", "content": "A"}, {"type": "RESPONSE", "content": "B"},
    ], "accumulated_token_usage": 5}}}, st)
    assert [(d.reasoning, d.content) for d in d1] == [("A", None), (None, "B")]
    assert st.current == "output" and st.tokens == 5
    d2 = process_update({"p": "response", "o": "BATCH", "v": [{"p": "accumulated_token_usage", "v": 9}]}, st)
    assert d2 == [] and st.tokens == 9
    d3 = process_update({"o": "APPEND", "v": "C"}, st)
    assert len(d3) == 1 and d3[0].content == "C"


def test_deepseek_web_is_registered_with_expected_capabilities():
    cls = get_adapter_class("deepseek-web")
    assert cls.function_call_supported() is False
    assert cls.stream_mode_supported() is True
    assert cls.multi_round_supported() is True