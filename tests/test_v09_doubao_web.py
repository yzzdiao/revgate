"""v0.9.0 豆包网页版渠道：适配器协议（Cookie + samantha SSE）、控制台绑定接口。"""
from __future__ import annotations

import json

import httpx
import pytest

from revgate_core import AdapterError, ChatRequest, get_adapter_class
from revgate_adapters.doubao_web import (
    DoubaoWebAdapter,
    LOGIN_EXPIRED_HINT,
    parse_cookie,
    parse_event,
)


def _ev(event_type: int, event_data) -> str:
    return "data: " + json.dumps({"event_type": event_type, "event_data": event_data}, ensure_ascii=False)


def _sse(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


def _msg(content: dict, content_type: int = 10000, reply_id: str = "1") -> dict:
    return {"message": {"content": json.dumps(content, ensure_ascii=False), "content_type": content_type, "reply_id": reply_id}}


async def _collect(adapter, req):
    return [d async for d in adapter.chat(req)]


def _adapter(handler, **cfg):
    base = {"cookie": "sessionid=sess-123456; ttwid=t-1; passport_csrf_token=csrf-abc", "_transport": httpx.MockTransport(handler)}
    base.update(cfg)
    return DoubaoWebAdapter(base)


# ---------------------------------------------------------------- 纯函数
def test_parse_cookie_and_register():
    c = parse_cookie("a=1; b=2=3;; c=4")
    assert c == {"a": "1", "b": "2=3", "c": "4"}
    cls = get_adapter_class("doubao-web")
    assert cls is not None and cls.type_name == "doubao-web" and cls.__name__ == "DoubaoWebAdapter"
    assert cls.function_call_supported() is False
    assert cls.emulated_function_call() is True
    assert cls.multi_round_supported() is True


def test_parse_event_variants():
    kind, ds, err = parse_event(json.loads(_ev(2001, _msg({"text": "你好"}, 10000))[6:]))
    assert (kind, err) == ("delta", None) and ds[0].content == "你好"

    # content_type=2008 深度思考：think + 可能夹带正文
    kind, ds, _ = parse_event({"event_type": 2001, "event_data": {"message": {"content": json.dumps({"think": "想", "text": "答"}), "content_type": 2008}}})
    assert [d.reasoning for d in ds] == ["想", None] and ds[1].content == "答"

    # content_type=10040 思考块（event_data 为 JSON 字符串也要能解析）
    ev = {"event_type": "2001", "event_data": json.dumps(_msg({"think": "推理"}, 10040))}
    kind, ds, _ = parse_event(ev)
    assert ds[0].reasoning == "推理"

    # 用户回显 reply_id=0 / 推荐追问 2002 / 结束 2003 / 错误 2005 / 心跳忽略
    assert parse_event({"event_type": 2001, "event_data": _msg({"text": "问题"}, 10000, reply_id="0")})[0] == "ignore"
    assert parse_event({"event_type": 2001, "event_data": _msg({"suggest": ["x"]}, 2002)})[0] == "ignore"
    assert parse_event({"event_type": 2003})[:2] == ("done", [])
    k, d, e = parse_event({"event_type": 2005, "event_data": {"msg": "boom"}})
    assert k == "done" and e and "boom" in e
    assert parse_event({"event_type": 1})[0] == "ignore"


# ---------------------------------------------------------------- 适配器
async def test_chat_stream_payload_params_headers_and_deltas():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = request.url
        seen["headers"] = dict(request.headers)
        seen["payload"] = json.loads(request.content)
        body = _sse([
            "event: message",
            _ev(1, {}),  # 心跳
            "",
            "event: message",
            _ev(2001, _msg({"text": "历史回显"}, 10000, reply_id="0")),
            "",
            "event: message",
            _ev(2001, _msg({"think": "先想一想"}, 10040)),
            "",
            "event: message",
            _ev(2001, _msg({"text": "豆包"}, 10000)),
            "",
            "event: message",
            _ev(2001, _msg({"text": "你好！"}, 2001)),
            "",
            "event: message",
            _ev(2003, {}),
        ])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    adapter = _adapter(handler)
    req = ChatRequest(model="doubao-web-think", messages=[
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "打个招呼"},
    ])
    out = await _collect(adapter, req)
    text = "".join(d.content or "" for d in out)
    think = "".join(d.reasoning or "" for d in out)
    assert text == "豆包你好！"
    assert think == "先想一想"
    assert out[-1].finish_reason == "stop"

    q = seen["url"].params
    assert seen["url"].host == "www.doubao.com" and seen["url"].path == "/samantha/chat/completion"
    assert q["aid"] == "497858" and q["samantha_web"] == "1" and q["device_platform"] == "web"
    assert q["fp"] and q["web_tab_id"] and q["device_id"] == q["tea_uuid"]
    assert "msToken" not in q  # Cookie 里没有 msToken 就不带
    assert seen["headers"]["x-tt-passport-csrf-token"] == "csrf-abc"
    assert seen["headers"]["agw-js-conv"] == "str"
    assert "sessionid=sess-123456" in seen["headers"]["cookie"]
    payload = seen["payload"]
    assert payload["completion_option"]["use_deep_think"] is True
    content = json.loads(payload["messages"][0]["content"])
    assert "打个招呼" in content["text"] and "你是助手" in content["text"]
    assert payload["messages"][0]["content_type"] == 2001
    assert payload["local_conversation_id"] and payload["local_message_id"]


async def test_chat_deep_think_flag_and_ms_token_from_cookie():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = request.url.params
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse([
            "event: message", _ev(2001, _msg({"text": "ok"}, 10000)), "", "event: message", _ev(2003, {}),
        ]))

    adapter = _adapter(handler, cookie="sessionid=s1; msToken=MT-real")
    await _collect(adapter, ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}]))
    assert seen["params"]["msToken"] == "MT-real"
    assert seen["payload"]["completion_option"]["use_deep_think"] is False

    # 请求 extra 显式覆盖
    await _collect(adapter, ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}], extra={"deep_think": True}))
    assert seen["payload"]["completion_option"]["use_deep_think"] is True


async def test_chat_non_sse_errors_translated():
    def auth_handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps({"code": 710012001, "msg": "登录已过期"}).encode())

    with pytest.raises(AdapterError) as ei:
        await _collect(_adapter(auth_handler), ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}]))
    assert "重新粘贴" in str(ei.value) and "sessionid" in str(ei.value)

    def risk_handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps({"code": 710022004, "msg": "验证码"}).encode())

    with pytest.raises(AdapterError) as ei2:
        await _collect(_adapter(risk_handler), ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}]))
    assert "风控" in str(ei2.value)

    def gateway_err_handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"event: gateway-error\ndata: {\"code\": 1001, \"message\": \"session expired\"}\n\n")

    with pytest.raises(AdapterError) as ei3:
        await _collect(_adapter(gateway_err_handler), ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}]))
    assert "登录态已失效" in str(ei3.value)


async def test_chat_empty_stream_and_missing_cookie():
    with pytest.raises(AdapterError) as ei:
        await _collect(DoubaoWebAdapter({"cookie": "ttwid=abc"}), ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}]))
    assert "sessionid" in str(ei.value)

    def empty(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"event: message\ndata: {\"event_type\": 2003, \"event_data\": {}}\n\n")

    with pytest.raises(AdapterError) as ei2:
        await _collect(_adapter(empty), ChatRequest(model="doubao-web", messages=[{"role": "user", "content": "hi"}]))
    assert "空响应" in str(ei2.value)


async def test_test_method_format_only_and_http_error():
    ok, msg = await DoubaoWebAdapter({"cookie": "ttwid=abc"}).test()
    assert ok is False and "sessionid" in msg
    # 默认不发消息（不打网络）：传输层一旦被调用就报错
    def boom(request):
        raise AssertionError("默认 test() 不应联网")

    ok, msg = await _adapter(boom).test()
    assert ok is True and msg == "ok"

    # 配置了 test_prompt 才联网探活
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(["event: message", _ev(2001, _msg({"text": "pong"})), ""]))

    ok, msg = await _adapter(handler, test_prompt="ping").test()
    assert ok is True


# ---------------------------------------------------------------- 控制台绑定
def test_doubao_bind_endpoint_creates_channel_and_masks_cookie(client):
    r = client.post("/api/auth/register", json={"username": "dbuser", "email": "db@example.com", "password": "password123"})
    assert r.status_code == 200, r.text

    # 缺少 sessionid 被拒
    bad = client.post("/api/me/doubao/bind", json={"cookie": "ttwid=abc; foo=bar"})
    assert bad.status_code == 400 and "sessionid" in bad.json()["detail"]

    cookie = "sessionid=sess-abcdef123456; ttwid=t-1; passport_csrf_token=csrf-1"
    r = client.post("/api/me/doubao/bind", json={"cookie": cookie})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["method"] == "cookie"
    ch = body["channel"]
    assert ch["type"] == "doubao-web"
    assert "doubao-web" in ch["models"] and "doubao-web-think" in ch["models"]
    assert ch["model_mapping"]["doubao"] == "doubao-web"
    # cookie 已脱敏，不返回原文
    assert "sess-abcdef123456" not in json.dumps(body)
    assert ch["config"]["cookie"] == "sessionid=...rf-1"

    # 再绑定一次是更新同一条渠道，不会重复建
    r2 = client.post("/api/me/doubao/bind", json={"cookie": "sessionid=only-session-value-12345678", "ms_token": "MT-2"})
    assert r2.status_code == 200
    chs = client.get("/api/me/channels").json()["items"]
    assert len([c for c in chs if c["type"] == "doubao-web"]) == 1
    db_ch = [c for c in chs if c["type"] == "doubao-web"][0]
    assert db_ch["name"] == "doubao-dbuser"
    assert db_ch["config"]["cookie"] == "sessionid=...5678"


# ---------------------------------------------------------------- 扫码一键获取
def test_doubao_qr_flow_binds_channel_automatically(client, monkeypatch):
    from revgate_server import doubao_browser, routes_user

    r = client.post("/api/auth/register", json={"username": "dbqr", "email": "dbqr@example.com", "password": "password123"})
    assert r.status_code == 200, r.text

    state = {"closed": 0}

    async def fake_launch():
        return {"page": object()}

    async def fake_qr(engine):
        return "data:image/png;base64,AAAA"

    async def fake_read(engine):
        return state.get("cookie", "")

    async def fake_close(engine):
        state["closed"] += 1

    monkeypatch.setattr(doubao_browser, "launch_login", fake_launch)
    monkeypatch.setattr(doubao_browser, "capture_qr", fake_qr)
    monkeypatch.setattr(doubao_browser, "read_cookie_header", fake_read)
    monkeypatch.setattr(doubao_browser, "close_engine", fake_close)

    start = client.post("/api/me/doubao/qr/start")
    assert start.status_code == 200, start.text
    sid = start.json()["session_id"]
    assert start.json()["qr"].startswith("data:image/png;base64,")

    p1 = client.get(f"/api/me/doubao/qr/{sid}")
    assert p1.status_code == 200 and p1.json()["status"] == "pending"

    # 模拟用户用豆包 App 扫码后浏览器出现 sessionid cookie
    state["cookie"] = "sessionid=qr-session-abcdef123456; ttwid=t-9; passport_csrf_token=csrf-9"
    p2 = client.get(f"/api/me/doubao/qr/{sid}")
    body = p2.json()
    assert body["status"] == "done"
    ch = body["channel"]
    assert ch["type"] == "doubao-web" and "doubao-web-think" in ch["models"]
    assert "qr-session-abcdef123456" not in json.dumps(body)
    assert state["closed"] == 1
    # 会话用一次即销毁
    assert client.get(f"/api/me/doubao/qr/{sid}").status_code == 404

    # 取消流程
    s2 = client.post("/api/me/doubao/qr/start").json()["session_id"]
    d = client.delete(f"/api/me/doubao/qr/{s2}")
    assert d.status_code == 200 and state["closed"] == 2


# ---------------------------------------------------------------- 浏览器脚本一键回传
def test_doubao_bind_token_script_roundtrip(app, client):
    from fastapi.testclient import TestClient

    # 跨源页面脚本调用时不带 RevGate 登录 Cookie：用无 cookie 的新客户端验证 token 鉴权
    anon = TestClient(app)
    from revgate_server import doubao_browser, routes_user

    r = client.post("/api/auth/register", json={"username": "dbtok", "email": "dbtok@example.com", "password": "password123"})
    assert r.status_code == 200, r.text

    # 用当前 client 的登录态生成脚本（未登录会 401）
    gen = client.post("/api/me/doubao/bind-token")
    assert gen.status_code == 200, gen.text
    data = gen.json()
    token, script = data["token"], data["script"]
    assert token and "bind-cookie" in script and "sessionid" in script and token in script

    # 生成后状态为 pending
    st = client.get(f"/api/me/doubao/bind-token/{token}").json()
    assert st["status"] == "pending"

    # 模拟在 doubao.com 页面执行脚本：text/plain 回传
    cookie = "sessionid=tok-session-abcdef123456; ttwid=t-1; passport_csrf_token=csrf-1"
    body = json.dumps({"token": token, "cookie": cookie})
    # 先用错误的 sessionid 校验
    bad = anon.post("/api/me/doubao/bind-cookie", content=json.dumps({"token": token, "cookie": "ttwid=abc"}), headers={"content-type": "text/plain"})
    assert bad.status_code == 400 and "sessionid" in bad.json()["detail"]
    assert bad.headers.get("access-control-allow-origin") == "*"

    # token 仍然是 pending，可重试
    ok = anon.post("/api/me/doubao/bind-cookie", content=body, headers={"content-type": "text/plain"})
    assert ok.status_code == 200, ok.text
    j = ok.json()
    assert j["ok"] is True and j["method"] == "bind-token"
    assert j["channel"]["type"] == "doubao-web"
    assert "tok-session-abcdef123456" not in json.dumps(j)
    assert ok.headers.get("access-control-allow-origin") == "*"

    # 状态变 done，token 一次性
    assert client.get(f"/api/me/doubao/bind-token/{token}").json()["status"] == "done"
    again = anon.post("/api/me/doubao/bind-cookie", content=body, headers={"content-type": "text/plain"})
    assert again.status_code == 400 and "已使用" in again.json()["detail"]

    # OPTIONS 预检返回 204 + CORS
    pre = client.options("/api/me/doubao/bind-cookie")
    assert pre.status_code == 204 and pre.headers.get("access-control-allow-origin") == "*"


# ---------------------------------------------------------------- DeepSeek 浏览器脚本一键回传
def test_deepseek_bind_token_script_roundtrip(app, client, monkeypatch):
    from fastapi.testclient import TestClient

    from revgate_server import deepseek_auth, routes_user

    r = client.post("/api/auth/register", json={"username": "dstok", "email": "dstok@example.com", "password": "password123"})
    assert r.status_code == 200, r.text

    seen_tokens: list[str] = []
    validated = {"token": "ds-user-token-abcdefghijklmnop123456"}

    async def fake_validate(tok: str):
        seen_tokens.append(tok)
        return None if tok == validated["token"] else "userToken 无效或已失效（INVALID_TOKEN），请重新登录获取"

    monkeypatch.setattr(routes_user, "deepseek_validate_token", fake_validate)

    gen = client.post("/api/me/deepseek/bind-token")
    assert gen.status_code == 200, gen.text
    d = gen.json()
    token, script = d["token"], d["script"]
    assert token and "bind-cookie" in script and "userToken" in script and "localStorage" in script
    assert client.get(f"/api/me/deepseek/bind-token/{token}").json()["status"] == "pending"

    anon = TestClient(app)
    # 无效 userToken → 400，且 token 不消耗，可重试
    bad = anon.post("/api/me/deepseek/bind-cookie", content=json.dumps({"token": token, "user_token": "bad-token"}), headers={"content-type": "text/plain"})
    assert bad.status_code == 400 and "无效" in bad.json()["detail"]
    assert bad.headers.get("access-control-allow-origin") == "*"
    assert client.get(f"/api/me/deepseek/bind-token/{token}").json()["status"] == "pending"

    ok = anon.post("/api/me/deepseek/bind-cookie", content=json.dumps({"token": token, "user_token": validated["token"]}), headers={"content-type": "text/plain"})
    assert ok.status_code == 200, ok.text
    j = ok.json()
    assert j["ok"] is True and j["method"] == "bind-token"
    ch = j["channel"]
    assert ch["type"] == "deepseek-web"
    assert validated["token"] not in json.dumps(ch)  # user_token 已脱敏
    assert seen_tokens == ["bad-token", validated["token"]]

    assert client.get(f"/api/me/deepseek/bind-token/{token}").json()["status"] == "done"
    again = anon.post("/api/me/deepseek/bind-cookie", content=json.dumps({"token": token, "user_token": validated["token"]}), headers={"content-type": "text/plain"})
    assert again.status_code == 400 and "已使用" in again.json()["detail"]
    pre = client.options("/api/me/deepseek/bind-cookie")
    assert pre.status_code == 204 and pre.headers.get("access-control-allow-origin") == "*"
