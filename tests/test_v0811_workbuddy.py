"""v0.8.11 腾讯 WorkBuddy 渠道：适配器协议、控制台授权登录/绑定、令牌自动续期。"""
from __future__ import annotations

import json

import httpx
import pytest

from revgate_core import AdapterError, ChatRequest
from revgate_adapters.workbuddy import WorkBuddyAdapter, extract_model_ids
from revgate_server import routes_user, workbuddy_auth


def _sse_raw(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


def _chunk(delta: dict | None = None, finish: str = "", usage: dict | None = None, model: str = "deepseek-v4.1-flash-free") -> str:
    d = {"role": "assistant", "content": "", "reasoning_content": "", "tool_calls": [], **(delta or {})}
    obj = {
        "id": "cmb-test",
        "model": model,
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": d, "finish_reason": finish}],
        "usage": usage,
    }
    return "data: " + json.dumps(obj, ensure_ascii=False)


async def _collect(adapter, req):
    return [d async for d in adapter.chat(req)]


# ---------------------------------------------------------------- 适配器
async def test_workbuddy_adapter_stream_oauth_and_payload():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["payload"] = json.loads(request.content)
        body = _sse_raw([
            ": heartbeat",
            "",
            _chunk({}),  # 空 delta（WorkBuddy 首帧就是这种）应被忽略
            _chunk({"reasoning_content": "先想想"}),
            "",
            _chunk({"content": "你好"}),
            "",
            _chunk({"tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": ""}, "index": 0}]}),
            "",
            _chunk({"tool_calls": [{"function": {"name": "", "arguments": '{"city":"北京"}'}, "index": 0}]}),
            "",
            _chunk({}, finish="tool_calls", usage={"prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18}),
            "",
            "data: [DONE]",
            "",
        ])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    adapter = WorkBuddyAdapter({
        "base_url": "https://www.workbuddy.cn",
        "auth_source": "oauth",
        "access_token": "eyJ-oauth-token-abcdef",
        "refresh_token": "rt-123",
        "user_id": "uid-9",
        "enterprise_id": "ent-7",
        "domain": "www.workbuddy.cn",
        "_transport": httpx.MockTransport(handler),
    })
    req = ChatRequest(
        model="deepseek-v4.1-flash",
        messages=[
            {"role": "developer", "content": "你是代码助手"},
            {"role": "user", "content": "北京天气"},
        ],
        stream=True,
        extra={
            "max_completion_tokens": 512,
            "stream_options": {"include_usage": True},
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
            "tool_choice": "auto",
        },
    )
    deltas = await _collect(adapter, req)

    assert seen["url"] == "https://www.workbuddy.cn/v2/chat/completions"
    h = seen["headers"]
    assert h["authorization"] == "Bearer eyJ-oauth-token-abcdef"
    assert h["x-user-id"] == "uid-9"
    assert h["x-enterprise-id"] == "ent-7" and h["x-tenant-id"] == "ent-7"
    assert h["x-domain"] == "www.workbuddy.cn"
    assert "WorkBuddy/5.9.3" in h["user-agent"]
    assert h["x-ide-type"] == "WorkBuddy"
    assert len(h["x-conversation-id"]) == 32 and h["x-conversation-request-id"]
    assert h["x-request-id"] and h["x-request-id"] == h["x-conversation-message-id"]

    p = seen["payload"]
    assert p["stream"] is True and p["model"] == "deepseek-v4.1-flash"
    assert "stream_options" not in p and "max_completion_tokens" not in p
    assert p["max_tokens"] == 512
    assert p["messages"][0]["role"] == "system" and p["messages"][0]["content"] == "你是代码助手"
    assert p["messages"][1]["role"] == "user"
    assert p["tools"] and p["tool_choice"] == "auto"

    assert "".join(d.reasoning or "" for d in deltas) == "先想想"
    assert any(d.content == "你好" for d in deltas)
    tc = [d.tool_calls for d in deltas if d.tool_calls]
    assert tc[0][0]["function"]["name"] == "get_weather"
    assert tc[1][0]["function"]["arguments"] == '{"city":"北京"}'
    assert deltas[-1].usage["total_tokens"] == 18
    assert any(d.finish_reason == "tool_calls" for d in deltas)


async def test_workbuddy_adapter_inserts_system_and_drops_none_tool_choice():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_raw([_chunk({"content": "ok"}), _chunk({}, finish="stop"), "data: [DONE]"]))

    adapter = WorkBuddyAdapter({"auth_source": "api-key", "api_key": "ck_t_abcdefgh12345678", "_transport": httpx.MockTransport(handler)})
    req = ChatRequest(
        model="auto",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
        extra={"tools": [{"type": "function", "function": {"name": "x"}}], "tool_choice": "none"},
    )
    deltas = await _collect(adapter, req)
    p = seen["payload"]
    assert p["messages"][0]["role"] == "system"
    assert "tools" not in p and "tool_choice" not in p
    assert "".join(d.content or "" for d in deltas) == "ok"


async def test_workbuddy_adapter_api_key_headers_and_401():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        return httpx.Response(401, json={"code": 401, "msg": "token expired"})

    adapter = WorkBuddyAdapter({"auth_source": "api-key", "api_key": "ck_live_key_12345678", "_transport": httpx.MockTransport(handler)})
    with pytest.raises(AdapterError) as ei:
        await _collect(adapter, ChatRequest(model="auto", messages=[{"role": "user", "content": "hi"}], stream=True))
    assert "invalid_token" in str(ei.value) and "重新登录" in str(ei.value)
    h = seen["headers"]
    assert h["x-api-key"] == "ck_live_key_12345678"
    assert h["authorization"] == "Bearer ck_live_key_12345678"
    assert h["x-user-id"] == "anonymous_12345678"

    ok, msg = await adapter.test()
    assert ok is False and "invalid_token" in msg


async def test_workbuddy_adapter_test_and_models_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/config"
        return httpx.Response(200, json={"code": 0, "data": {"models": [{"id": "auto"}]}})

    adapter = WorkBuddyAdapter({"auth_source": "oauth", "access_token": "tok", "user_id": "u1", "_transport": httpx.MockTransport(handler)})
    ok, msg = await adapter.test()
    assert ok is True and msg == "ok"


def test_extract_model_ids_filters_media_and_merges_agents():
    data = {
        "code": 0,
        "data": {
            "models": [
                {"id": "auto", "tags": ["craft"]},
                {"id": "hunyuan-image-alpha-edit", "tags": ["image-to-image"]},
                {"id": "kling-video-v3", "tags": ["text-to-video"]},
                {"id": "deepseek-v4.1-flash", "tags": ["craft", "badge:限时免费:#FF0000"]},
            ],
            "agents": {"cli": {"models": [{"id": "glm-5.3"}, {"id": "auto"}]}},
        },
    }
    ids = extract_model_ids(data)
    assert ids == ["auto", "deepseek-v4.1-flash", "glm-5.3"]


# ---------------------------------------------------------------- 控制台绑定
def test_workbuddy_login_flow_binds_channel_with_masking(app, client, monkeypatch):
    r = client.post("/api/auth/register", json={"username": "wbuser", "email": "wb@example.com", "password": "password123"})
    assert r.status_code == 200, r.text

    async def fake_start():
        return {"state": "st-1", "auth_url": "https://www.workbuddy.cn/login?platform=workbuddy&state=st-1"}

    state = {"calls": 0}

    async def fake_poll(_state):
        state["calls"] += 1
        if state["calls"] == 1:
            return {"status": "pending"}
        return {
            "status": "done",
            "tokens": {
                "access_token": "eyJ-access-token-1234567890",
                "refresh_token": "rt-refresh-token-1234567890",
                "expires_at": 1900000000000,
                "refresh_expires_at": 1902000000000,
            },
            "account": {"uid": "10086", "nickname": "杨宗保", "enterprise_id": ""},
        }

    async def fake_models(_cfg):
        return ["auto", "glm-5.3", "deepseek-v4.1-flash"]

    monkeypatch.setattr(routes_user, "workbuddy_start_login", fake_start)
    monkeypatch.setattr(routes_user, "workbuddy_poll_login", fake_poll)
    monkeypatch.setattr(routes_user, "workbuddy_fetch_models", fake_models)

    s = client.post("/api/me/workbuddy/login/start")
    assert s.status_code == 200, s.text
    d = s.json()
    assert d["auth_url"].startswith("https://www.workbuddy.cn/login?platform=workbuddy")
    sid = d["session_id"]

    p1 = client.get(f"/api/me/workbuddy/login/{sid}")
    assert p1.status_code == 200 and p1.json()["status"] == "pending"

    p2 = client.get(f"/api/me/workbuddy/login/{sid}")
    body = p2.json()
    assert body["status"] == "done" and body["auto_refresh"] is True
    assert body["account"]["nickname"] == "杨宗保"
    ch = body["channel"]
    assert ch["type"] == "workbuddy" and ch["auto_refresh"] is True
    assert ch["models"] == ["auto", "glm-5.3", "deepseek-v4.1-flash"]
    assert ch["model_mapping"] == {"workbuddy": "auto"}
    # 令牌脱敏
    assert "eyJ-access-token-1234567890" not in json.dumps(ch)
    assert ch["config"]["access_token"].endswith("7890") and "..." in ch["config"]["access_token"]
    assert ch["config"]["refresh_token"].endswith("7890")
    assert ch["config"]["user_id"] == "10086"

    # 会话用完即删
    assert client.get(f"/api/me/workbuddy/login/{sid}").status_code == 404

    # 渠道列表里能看到且正常
    items = client.get("/api/me/channels").json()["items"]
    wb = [c for c in items if c["type"] == "workbuddy"]
    assert len(wb) == 1 and wb[0]["healthy"] is True


def test_workbuddy_api_key_bind_errors_and_success(app, client, monkeypatch):
    r = client.post("/api/auth/register", json={"username": "wbkey", "email": "wbkey@example.com", "password": "password123"})
    assert r.status_code == 200, r.text

    r = client.post("/api/me/workbuddy/api-key", json={"api_key": ""})
    assert r.status_code == 400 and "API Key" in r.json()["detail"]

    async def bad(_key):
        return False, "API Key 无效或已过期", []

    monkeypatch.setattr(routes_user, "workbuddy_validate_api_key", bad)
    r = client.post("/api/me/workbuddy/api-key", json={"api_key": "ck_bad"})
    assert r.status_code == 400 and "无效" in r.json()["detail"]

    async def good(_key):
        return True, "ok", ["auto", "glm-5.3"]

    monkeypatch.setattr(routes_user, "workbuddy_validate_api_key", good)
    r = client.post("/api/me/workbuddy/api-key", json={"api_key": "ck_live_abcdefgh12345678"})
    assert r.status_code == 200, r.text
    ch = r.json()["channel"]
    assert ch["type"] == "workbuddy" and ch["auto_refresh"] is False
    assert ch["config"]["auth_source"] == "api-key"
    assert ch["config"]["api_key"].startswith("ck_live_ab") and ch["config"]["api_key"].endswith("5678")
    assert ch["models"] == ["auto", "glm-5.3"]


# ---------------------------------------------------------------- 令牌续期
class _FakeResp:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeClient:
    calls: list = []
    response: _FakeResp | None = None

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        _FakeClient.calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        return _FakeClient.response


def _new_db_cfg(tmp_path):
    from revgate_core import AppConfig, DatabaseConfig

    return AppConfig(
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'wb_test.db'}"),
        watchdog={"enabled": False},
    )


async def test_workbuddy_token_refresher_success_and_failure(tmp_path, monkeypatch):
    from revgate_core import Channel, Database

    cfg = _new_db_cfg(tmp_path)
    db = Database(cfg.database.url)
    await db.init()
    async with db.session() as s:
        ch = Channel(
            name="wb-refresh",
            type="workbuddy",
            config=json.dumps(
                {"auth_source": "oauth", "access_token": "old-access", "refresh_token": "rt-old", "domain": "www.workbuddy.cn"},
                ensure_ascii=False,
            ),
        )
        s.add(ch)
        await s.commit()
        await s.refresh(ch)
        cid = ch.id

    _FakeClient.calls = []
    monkeypatch.setattr(workbuddy_auth.httpx, "AsyncClient", _FakeClient)
    _FakeClient.response = _FakeResp(200, {"code": 0, "data": {"accessToken": "new-access", "refreshToken": "rt-new", "expiresIn": 2419200}})
    ok, msg = await workbuddy_auth.WorkBuddyTokenRefresher(db, min_interval=0).refresh(cid)
    assert ok is True and msg == "refreshed"
    call = _FakeClient.calls[-1]
    call_headers = {k.lower(): v for k, v in call["headers"].items()}
    assert call["url"] == "https://www.workbuddy.cn/v2/plugin/auth/token/refresh"
    assert call_headers["x-refresh-token"] == "rt-old"
    assert call_headers["x-auth-refresh-source"] == "plugin"
    assert call_headers["x-domain"] == "www.workbuddy.cn"

    async with db.session() as s:
        fresh = await s.get(Channel, cid)
        scfg = json.loads(fresh.config)
        assert scfg["access_token"] == "new-access" and scfg["refresh_token"] == "rt-new"
        assert scfg["expires_at"] and fresh.healthy is True and fresh.last_error is None

    # 失败：refresh token 也失效 → 返回 relogin_required 并写可读错误
    _FakeClient.response = _FakeResp(401, {"code": 401, "msg": "invalid refresh token"})
    ok2, msg2 = await workbuddy_auth.WorkBuddyTokenRefresher(db, min_interval=0).refresh(cid)
    assert ok2 is False and msg2 == "relogin_required"
    async with db.session() as s:
        bad = await s.get(Channel, cid)
        assert "重新登录" in bad.last_error and "invalid refresh token" in bad.last_error
    await db.dispose()


async def test_token_refresher_dispatch_by_channel_type(tmp_path, monkeypatch):
    from revgate_core import Channel
    from revgate_server import create_app

    app = create_app(_new_db_cfg(tmp_path), start_watchdog=False)
    await app.state.db.init()
    async with app.state.db.session() as s:
        ch = Channel(
            name="wb-dispatch",
            type="workbuddy",
            config=json.dumps({"auth_source": "oauth", "access_token": "a", "refresh_token": "r"}, ensure_ascii=False),
        )
        s.add(ch)
        await s.commit()
        await s.refresh(ch)
        cid = ch.id
    called = {}

    async def fake_wb_refresh(channel_id):
        called["wb"] = channel_id
        return True, "refreshed"

    monkeypatch.setattr(app.state.workbuddy_refresher, "refresh", fake_wb_refresh)
    ok, msg = await app.state.service.token_refresher(cid)
    assert ok is True and called.get("wb") == cid
    await app.state.db.dispose()
