"""HTTP 接口端到端测试：管理 API + OpenAI 兼容接口 + 失败切换 + 心跳摘除。"""
from __future__ import annotations

import json


def _chat(client, key, model="mock-gpt", stream=False, content="你好"):
    return client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": content}], "stream": stream},
    )


def _parse_sse(text: str):
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            data = line[6:].strip()
            events.append(data if data == "[DONE]" else json.loads(data))
    return events


# ---------------------------------------------------------------- 管理 API 鉴权
def test_admin_requires_token(client):
    assert client.get("/admin/api/channels").status_code == 401
    assert client.get("/admin/api/channels", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.post("/admin/api/auth/check", headers={"Authorization": "Bearer test-admin-token"}).status_code == 200


def test_healthz_and_admin_page(client):
    assert client.get("/healthz").json() == {"ok": True}
    r = client.get("/admin")
    assert r.status_code == 200 and "RevGate" in r.text


# ---------------------------------------------------------------- 渠道/令牌管理
def test_channel_crud(client, admin_headers):
    r = client.post("/admin/api/channels", json={"name": "echo", "type": "mock-echo"}, headers=admin_headers)
    assert r.status_code == 200
    ch = r.json()
    assert ch["models"] == ["mock-gpt"]  # 未传 models 时取适配器默认
    cid = ch["id"]

    # 重名拒绝
    assert client.post("/admin/api/channels", json={"name": "echo", "type": "mock-echo"}, headers=admin_headers).status_code == 400
    # 未知适配器拒绝
    assert client.post("/admin/api/channels", json={"name": "x", "type": "nope"}, headers=admin_headers).status_code == 400

    r = client.patch(f"/admin/api/channels/{cid}", json={"priority": 1, "enabled": False}, headers=admin_headers)
    assert r.json()["priority"] == 1 and r.json()["enabled"] is False

    assert client.delete(f"/admin/api/channels/{cid}", headers=admin_headers).json() == {"ok": True}
    assert client.get("/admin/api/channels", headers=admin_headers).json()["items"] == []


def test_key_crud_and_key_list_exposes_copyable_key(client, admin_headers):
    r = client.post("/admin/api/keys", json={"name": "app1"}, headers=admin_headers)
    body = r.json()
    assert body["key"].startswith("sk-rev-")
    ks = client.get("/admin/api/keys", headers=admin_headers).json()["items"]
    # v0.7.2 起列表返回完整 key 供控制台快捷复制（key_preview 仍保留）
    assert len(ks) == 1 and ks[0]["key"] == body["key"] and ks[0]["key_preview"].startswith("sk-rev-")

    kid = body["id"]
    assert client.patch(f"/admin/api/keys/{kid}", json={"enabled": False}, headers=admin_headers).json()["enabled"] is False
    assert client.delete(f"/admin/api/keys/{kid}", headers=admin_headers).json() == {"ok": True}


def test_adapters_endpoint_lists_builtins(client, admin_headers):
    items = client.get("/admin/api/adapters", headers=admin_headers).json()["items"]
    assert {"mock-echo", "openai-compat", "web-session"} <= {i["type"] for i in items}


# ---------------------------------------------------------------- OpenAI 接口
def test_requires_valid_api_key(client, make_channel, make_key):
    make_channel("echo")
    assert _chat(client, "sk-rev-invalid").status_code == 401
    key = make_key()
    r = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200
    assert [m["id"] for m in r.json()["data"]] == ["mock-gpt"]


def test_chat_non_stream(client, make_channel, make_key):
    make_channel("echo")
    key = make_key()
    r = _chat(client, key, content="hello")
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "echo: hello"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"]["total_tokens"] > 0


def test_chat_stream_sse(client, make_channel, make_key):
    make_channel("echo")
    key = make_key()
    r = _chat(client, key, stream=True, content="stream me")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(r.text)
    assert events[-1] == "[DONE]"
    chunks = [e for e in events if e != "[DONE]"]
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
    assert content == "echo: stream me"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["total_tokens"] > 0


def test_unknown_model_returns_503_openai_error(client, make_channel, make_key):
    make_channel("echo")
    key = make_key()
    r = _chat(client, key, model="does-not-exist")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "no_channel"


# ---------------------------------------------------------------- 失败切换
def test_failover_before_first_token(client, make_channel, make_key):
    make_channel("bad", "mock-fail", models=["shared"], priority=1)
    make_channel("good", "mock-echo", models=["shared"], priority=10)
    key = make_key()
    r = _chat(client, key, model="shared", stream=True, content="x")
    assert r.status_code == 200
    chunks = [e for e in _parse_sse(r.text) if e != "[DONE]"]
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
    assert content == "echo: x"

    # 第一次失败只累计次数，未达 fail_limit=2 前仍保持健康
    chs = {c["name"]: c for c in client.get("/admin/api/channels", headers={"X-Admin-Token": "test-admin-token"}).json()["items"]}
    assert chs["bad"]["fail_count"] == 1 and chs["bad"]["healthy"] is True
    assert chs["good"]["healthy"] is True

    # 第二次请求：bad 再次失败，累计到 fail_limit 被摘除，请求仍由 good 兜住
    r2 = _chat(client, key, model="shared", stream=False, content="y")
    assert r2.status_code == 200 and r2.json()["choices"][0]["message"]["content"] == "echo: y"
    chs = {c["name"]: c for c in client.get("/admin/api/channels", headers={"X-Admin-Token": "test-admin-token"}).json()["items"]}
    assert chs["bad"]["fail_count"] == 2 and chs["bad"]["healthy"] is False


def test_all_channels_failed_returns_502(client, make_channel, make_key):
    make_channel("bad1", "mock-fail", models=["solo"], priority=1)
    key = make_key()
    r = _chat(client, key, model="solo")
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "upstream_error"


# ---------------------------------------------------------------- 心跳巡检
def test_manual_test_endpoint_disables_after_fail_limit(client, make_channel, admin_headers, make_key):
    ch = make_channel("bad", "mock-fail", models=["hb-model"])
    cid = ch["id"]
    r1 = client.post(f"/admin/api/channels/{cid}/test", headers=admin_headers)
    assert r1.json()["ok"] is False
    r2 = client.post(f"/admin/api/channels/{cid}/test", headers=admin_headers)
    assert r2.json()["ok"] is False

    chs = client.get("/admin/api/channels", headers=admin_headers).json()["items"]
    assert chs[0]["healthy"] is False and chs[0]["fail_count"] == 2 and chs[0]["last_error"] == "mock failure"

    # 被摘除后请求返回 503
    key = make_key()
    assert _chat(client, key, model="hb-model").status_code == 503

    # 管理员重新启用后复位
    r = client.patch(f"/admin/api/channels/{cid}", json={"enabled": True}, headers=admin_headers)
    assert r.json()["healthy"] is True and r.json()["fail_count"] == 0


# ---------------------------------------------------------------- 日志与概览
def test_logs_and_overview(client, make_channel, make_key, admin_headers):
    make_channel("echo")
    key = make_key("app")
    _chat(client, key)
    logs = client.get("/admin/api/logs", headers=admin_headers).json()
    assert logs["total"] == 1
    item = logs["items"][0]
    assert item["status"] == "ok" and item["channel_name"] == "echo" and item["key_name"] == "app"

    ov = client.get("/admin/api/overview", headers=admin_headers).json()
    assert ov["channels_total"] == 1 and ov["requests_total"] == 1 and ov["keys_total"] == 1