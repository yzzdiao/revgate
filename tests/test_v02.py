"""v0.2 新能力测试：Anthropic 兼容层、缓存、配额/RPM、渠道并发上限、首 token 超时、用量统计、适配器热重载。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from revgate_core import AppConfig, CacheConfig, DatabaseConfig, GatewayConfig

from conftest import ADMIN_TOKEN

ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


def _parse_sse(text: str):
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            data = line[6:].strip()
            events.append(data if data == "[DONE]" else json.loads(data))
    return events


def _parse_anthropic_sse(text: str):
    """返回 [(event_name, data_obj), ...]"""
    out = []
    cur_event = None
    for line in text.splitlines():
        if line.startswith("event: "):
            cur_event = line[7:].strip()
        elif line.startswith("data: "):
            out.append((cur_event, json.loads(line[6:].strip())))
    return out


# ================================================================ Anthropic /v1/messages
def test_anthropic_non_stream(client, make_channel, make_key):
    make_channel("echo")
    key = make_key()
    r = client.post(
        "/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
        json={
            "model": "mock-gpt",
            "max_tokens": 64,
            "system": "你是助手",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "你好"}]}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["type"] == "message" and body["role"] == "assistant"
    assert body["content"] == [{"type": "text", "text": "echo: 你好"}]
    assert body["stop_reason"] == "end_turn"
    assert body["usage"]["output_tokens"] > 0
    assert body["id"].startswith("msg_")


def test_anthropic_stream(client, make_channel, make_key):
    make_channel("echo")
    key = make_key()
    r = client.post(
        "/v1/messages",
        headers={"x-api-key": key},
        json={
            "model": "mock-gpt",
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": "流式"}],
        },
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _parse_anthropic_sse(r.text)
    names = [e[0] for e in events]
    assert names[0] == "message_start"
    assert names[1] == "content_block_start"
    assert names[-2] == "message_delta"
    assert names[-1] == "message_stop"
    text = "".join(
        d["delta"]["text"]
        for name, d in events
        if name == "content_block_delta" and d["delta"]["type"] == "text_delta"
    )
    assert text == "echo: 流式"
    delta_event = [d for n, d in events if n == "message_delta"][0]
    assert delta_event["delta"]["stop_reason"] == "end_turn"
    assert delta_event["usage"]["output_tokens"] > 0


def test_anthropic_rejects_tools_for_now(client, make_channel, make_key):
    make_channel("echo")
    key = make_key()
    r = client.post(
        "/v1/messages",
        headers={"x-api-key": key},
        json={"model": "mock-gpt", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}],
              "tools": [{"name": "t", "input_schema": {"type": "object"}}]},
    )
    assert r.status_code == 400
    assert r.json()["type"] == "error"


def test_anthropic_bad_key_uses_error_shape(client, make_channel):
    make_channel("echo")
    r = client.post(
        "/v1/messages",
        headers={"x-api-key": "sk-rev-bad"},
        json={"model": "mock-gpt", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 401
    # 复用 OpenAI 形态的鉴权错误（客户端只关心 401 + error 对象）
    assert "error" in r.json()


# ================================================================ 响应缓存
def test_cache_hit_non_stream_and_stream_replay(client, make_channel, make_key, admin_headers):
    make_channel("echo")
    key = make_key()
    headers = {"Authorization": f"Bearer {key}"}
    body = {"model": "mock-gpt", "messages": [{"role": "user", "content": "cache me"}]}

    r1 = client.post("/v1/chat/completions", json=body, headers=headers)
    assert r1.status_code == 200 and "X-RevGate-Cache" not in r1.headers

    r2 = client.post("/v1/chat/completions", json=body, headers=headers)
    assert r2.status_code == 200
    assert r2.headers.get("X-RevGate-Cache") == "hit"
    assert r2.json()["choices"][0]["message"]["content"] == "echo: cache me"

    # 流式请求命中同一缓存 → 重放 SSE
    r3 = client.post("/v1/chat/completions", json={**body, "stream": True}, headers=headers)
    assert r3.status_code == 200 and r3.headers.get("X-RevGate-Cache") == "hit"
    chunks = [e for e in _parse_sse(r3.text) if e != "[DONE]"]
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
    assert content == "echo: cache me"

    # 命中缓存不产生新的请求日志（只有第一次真实请求记了 1 条）
    logs = client.get("/admin/api/logs", headers=admin_headers).json()
    assert logs["total"] == 1


def test_cache_can_be_disabled(tmp_path):
    cfg = AppConfig(
        admin={"token": ADMIN_TOKEN},
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'nocache.db'}"),
        watchdog={"enabled": False},
        cache=CacheConfig(enabled=False),
    )
    from revgate_server import create_app

    app = create_app(cfg, start_watchdog=False)
    with TestClient(app) as c:
        c.post("/admin/api/channels", json={"name": "echo", "type": "mock-echo"}, headers=ADMIN_HEADERS)
        key = c.post("/admin/api/keys", json={"name": "k"}, headers=ADMIN_HEADERS).json()["key"]
        h = {"Authorization": f"Bearer {key}"}
        body = {"model": "mock-gpt", "messages": [{"role": "user", "content": "x"}]}
        assert "X-RevGate-Cache" not in c.post("/v1/chat/completions", json=body, headers=h).headers
        assert "X-RevGate-Cache" not in c.post("/v1/chat/completions", json=body, headers=h).headers


# ================================================================ 配额 / RPM
def test_quota_tokens_exhausted_returns_429(client, make_channel, admin_headers):
    make_channel("echo")
    # mock-echo 对 "hi" 的 usage：prompt=2, completion=len("echo: hi")=8 → total=10
    k = client.post("/admin/api/keys", json={"name": "quota", "quota_tokens": 10}, headers=admin_headers).json()
    assert k["quota_tokens"] == 10 and k["used_tokens"] == 0
    h = {"Authorization": f"Bearer {k['key']}"}
    r1 = client.post("/v1/chat/completions", json={"model": "mock-gpt", "messages": [{"role": "user", "content": "hi"}]}, headers=h)
    assert r1.status_code == 200

    keys = client.get("/admin/api/keys", headers=admin_headers).json()["items"]
    assert keys[0]["used_tokens"] == 10

    r2 = client.post("/v1/chat/completions", json={"model": "mock-gpt", "messages": [{"role": "user", "content": "again"}]}, headers=h)
    assert r2.status_code == 429
    err = r2.json()["error"]
    assert err["code"] == "quota_exceeded" and err["type"] == "insufficient_quota"

    # 提高额度后恢复可用
    client.patch(f"/admin/api/keys/{k['id']}", json={"quota_tokens": 100}, headers=admin_headers)
    r3 = client.post("/v1/chat/completions", json={"model": "mock-gpt", "messages": [{"role": "user", "content": "again"}]}, headers=h)
    assert r3.status_code == 200


def test_rpm_limit_returns_429(client, make_channel, admin_headers):
    make_channel("echo")
    k = client.post("/admin/api/keys", json={"name": "rpm", "rpm_limit": 1}, headers=admin_headers).json()
    h = {"Authorization": f"Bearer {k['key']}"}

    r1 = client.post("/v1/chat/completions", json={"model": "mock-gpt", "messages": [{"role": "user", "content": "a"}]}, headers=h)
    assert r1.status_code == 200
    r2 = client.post("/v1/chat/completions", json={"model": "mock-gpt", "messages": [{"role": "user", "content": "b"}]}, headers=h)
    assert r2.status_code == 429
    assert r2.json()["error"]["code"] == "rate_limit_exceeded"


# ================================================================ 渠道并发上限
async def test_channel_concurrency_cap_skips_and_releases(app):
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            h = ADMIN_HEADERS
            await ac.post("/admin/api/channels", json={
                "name": "slow", "type": "mock-slow", "models": ["slow-model"], "priority": 1,
                "max_concurrency": 1, "config": {"delay": 0.3},
            }, headers=h)
            await ac.post("/admin/api/channels", json={
                "name": "echo", "type": "mock-echo", "models": ["slow-model"], "priority": 10,
            }, headers=h)
            key = (await ac.post("/admin/api/keys", json={"name": "k"}, headers=h)).json()["key"]
            auth = {"Authorization": f"Bearer {key}"}

            async def call(tag: str) -> str:
                r = await ac.post("/v1/chat/completions", json={
                    "model": "slow-model", "messages": [{"role": "user", "content": tag}],
                }, headers=auth)
                assert r.status_code == 200, r.text
                return r.json()["choices"][0]["message"]["content"]

            # 两个请求并发：一个占住 slow（并发上限 1），另一个被跳到 echo 兜底
            r1, r2 = await asyncio.gather(call("a"), call("b"))
            got = sorted([r1, r2])
            slow_ones = [x for x in got if x.startswith("slow: ")]
            echo_ones = [x for x in got if x.startswith("echo: ")]
            assert len(slow_ones) == 1 and len(echo_ones) == 1

            # 并发释放后，下一个请求重新走 slow
            r3 = await call("c")
            assert r3 == "slow: c"


# ================================================================ 首 token 超时切换
def test_first_token_timeout_failover(tmp_path):
    cfg = AppConfig(
        admin={"token": ADMIN_TOKEN},
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'timeout.db'}"),
        watchdog={"enabled": False},
        gateway=GatewayConfig(first_token_timeout=0.2),
        cache=CacheConfig(enabled=False),
    )
    from revgate_server import create_app

    app = create_app(cfg, start_watchdog=False)
    with TestClient(app) as c:
        h = ADMIN_HEADERS
        c.post("/admin/api/channels", json={"name": "hang", "type": "mock-hang", "models": ["hang-model"], "priority": 1}, headers=h)
        c.post("/admin/api/channels", json={"name": "echo", "type": "mock-echo", "models": ["hang-model"], "priority": 10}, headers=h)
        key = c.post("/admin/api/keys", json={"name": "k"}, headers=h).json()["key"]

        r = c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                   json={"model": "hang-model", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "echo: hi"

        chs = {x["name"]: x for x in c.get("/admin/api/channels", headers=h).json()["items"]}
        assert chs["hang"]["fail_count"] == 1
        assert "首 token 超时" in chs["hang"]["last_error"]
        assert chs["echo"]["healthy"] is True


# ================================================================ 用量统计
def test_usage_stats_and_overview_tokens(client, make_channel, make_key, admin_headers):
    make_channel("echo")
    key = make_key("app")
    h = {"Authorization": f"Bearer {key}"}
    for text in ("a", "bb"):
        assert client.post("/v1/chat/completions", json={"model": "mock-gpt", "messages": [{"role": "user", "content": text}]}, headers=h).status_code == 200
    # 一个失败请求（未知模型）也应计入统计的 requests
    client.post("/v1/chat/completions", json={"model": "nope", "messages": [{"role": "user", "content": "x"}]}, headers=h)

    stats = client.get("/admin/api/stats/usage?days=7", headers=admin_headers).json()
    assert len(stats["days"]) == 1
    day = stats["days"][0]
    # 2 次成功 mock-echo："a" total=1+7=8；"bb" total=2+8=10 → 18
    assert day["total_tokens"] == 18
    assert day["requests"] == 2
    assert stats["by_key"][0]["key_name"] == "app" and stats["by_key"][0]["total_tokens"] == 18
    assert stats["by_channel"][0]["channel_name"] == "echo"

    ov = client.get("/admin/api/overview", headers=admin_headers).json()
    assert ov["tokens_total"] == 18 and ov["tokens_today"] == 18

    logs = client.get("/admin/api/logs", headers=admin_headers).json()["items"]
    assert sorted(item["total_tokens"] for item in logs)[:2] == [8, 10]


# ================================================================ 渠道权重 / 新字段
def test_channel_weight_and_concurrency_fields(client, admin_headers):
    ch = client.post("/admin/api/channels", json={
        "name": "w", "type": "mock-echo", "weight": 3, "max_concurrency": 2,
    }, headers=admin_headers).json()
    assert ch["weight"] == 3 and ch["max_concurrency"] == 2
    ch2 = client.patch(f"/admin/api/channels/{ch['id']}", json={"weight": 5, "max_concurrency": 0}, headers=admin_headers).json()
    assert ch2["weight"] == 5 and ch2["max_concurrency"] == 0


# ================================================================ 适配器热重载
def test_adapters_hot_reload(client, admin_headers, make_channel, make_key):
    from revgate_core import get_adapter_class

    before = get_adapter_class("mock-echo")
    r = client.post("/admin/api/adapters/reload", headers=admin_headers)
    assert r.status_code == 200, r.text
    assert "mock-echo" in r.json()["adapters"]
    after = get_adapter_class("mock-echo")
    assert after is not before  # reload 生成了新的类对象
    assert after.type_name == "mock-echo"

    # 重载后服务照常可用
    make_channel("echo")
    key = make_key()
    resp = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "mock-gpt", "messages": [{"role": "user", "content": "reload"}]})
    assert resp.status_code == 200 and resp.json()["choices"][0]["message"]["content"] == "echo: reload"


def test_adapters_reload_requires_admin(client):
    assert client.post("/admin/api/adapters/reload").status_code == 401