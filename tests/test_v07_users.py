"""v0.6 多用户：注册登录、令牌/渠道隔离、站内绑定 DeepSeek、管理端用户列表。"""
from __future__ import annotations

import base64
import re

from fastapi.testclient import TestClient


def _register(c: TestClient, username: str, password: str = "password123", email: str | None = None) -> dict:
    r = c.post(
        "/api/auth/register",
        json={"username": username, "email": email or f"{username}@example.com", "password": password},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _captcha(c: TestClient) -> tuple[str, str]:
    r = c.get("/api/auth/captcha")
    assert r.status_code == 200, r.text
    d = r.json()
    svg = base64.b64decode(d["image"].split(",", 1)[1]).decode("utf-8")
    code = "".join(re.findall(r"<text[^>]*>([^<]+)</text>", svg))
    assert len(code) == 4, svg
    return d["id"], code


def _login(c: TestClient, identifier: str, password: str):
    cid, code = _captcha(c)
    return c.post(
        "/api/auth/login",
        json={"username": identifier, "password": password, "captcha_id": cid, "captcha_code": code},
    )


def test_register_login_logout_and_me(client):
    _register(client, "alice")
    me = client.get("/api/me")
    assert me.status_code == 200 and me.json()["username"] == "alice" and me.json()["role"] == "user"
    # 重名拒绝
    r2 = TestClient(client.app).post(
        "/api/auth/register",
        json={"username": "alice", "email": "alice2@example.com", "password": "password123"},
    )
    assert r2.status_code == 400
    # 退出后未登录
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/me").status_code == 401
    # 密码错误拒绝
    bad = _login(client, "alice", "wrong-pass")
    assert bad.status_code == 401
    ok = _login(client, "alice", "password123")
    assert ok.status_code == 200
    # 支持邮箱登录（大小写不敏感）
    assert client.post("/api/auth/logout").status_code == 200
    ok_mail = _login(client, "ALICE@example.com", "password123")
    assert ok_mail.status_code == 200 and ok_mail.json()["username"] == "alice"


def test_keys_and_channels_are_isolated_per_user(app, client, admin_headers):
    c1 = client
    _register(c1, "alice")
    c2 = TestClient(app)
    _register(c2, "bob")

    a = c1.post("/api/me/keys", json={"name": "alice-key"}).json()
    b = c2.post("/api/me/keys", json={"name": "bob-key"}).json()
    a_key, b_key = a["key"], b["key"]

    # 管理员给 alice 建一个归属渠道，再建一个系统共享渠道
    alice_id = c1.get("/api/me").json()["id"]
    r = c1.post(
        "/admin/api/channels",
        headers=admin_headers,
        json={"name": "alice-only", "type": "mock-echo", "models": ["alice-model"], "owner_user_id": alice_id},
    )
    assert r.status_code == 200, r.text
    ch = r.json()
    assert ch["owner_user_id"] == alice_id
    r = c1.post("/admin/api/channels", headers=admin_headers, json={"name": "shared", "type": "mock-echo", "models": ["shared-model"]})
    assert r.status_code == 200

    # 模型可见性：alice 看得到自己的 + 共享的；bob 只看得到共享的
    h1 = {"Authorization": f"Bearer {a_key}"}
    h2 = {"Authorization": f"Bearer {b_key}"}
    models_a = {m["id"] for m in c1.get("/v1/models", headers=h1).json()["data"]}
    models_b = {m["id"] for m in c2.get("/v1/models", headers=h2).json()["data"]}
    assert "alice-model" in models_a and "shared-model" in models_a
    assert "alice-model" not in models_b and "shared-model" in models_b

    # 转发：bob 不能路由到 alice 的渠道；alice 可以；共享渠道两人都能用
    def chat(c, h, model):
        return c.post("/v1/chat/completions", headers=h, json={"model": model, "messages": [{"role": "user", "content": "hi"}]})

    assert chat(c2, h2, "alice-model").status_code == 503
    assert chat(c1, h1, "alice-model").status_code == 200
    assert chat(c2, h2, "shared-model").status_code == 200

    # 令牌互不可见 / 不可改
    assert [k["name"] for k in c2.get("/api/me/keys").json()["items"]] == ["bob-key"]
    assert c2.patch(f"/api/me/keys/{a['id']}", json={"enabled": False}).status_code == 404
    assert c2.delete(f"/api/me/keys/{a['id']}").status_code == 404

    # 管理端：用户列表 + 令牌归属
    users = c1.get("/admin/api/users", headers=admin_headers).json()["items"]
    assert {u["username"] for u in users} >= {"alice", "bob"}
    owners = {k["owner"] for k in c1.get("/admin/api/keys", headers=admin_headers).json()["items"]}
    assert {"alice", "bob"} <= owners
    # 停用 bob 后其会话被拒
    bob_id = c2.get("/api/me").json()["id"]
    assert c1.patch(f"/admin/api/users/{bob_id}", headers=admin_headers, json={"enabled": False}).status_code == 200
    assert c2.get("/api/me").status_code == 401


def test_bind_deepseek_with_pasted_token_creates_owned_channel(app, client, admin_headers, monkeypatch):
    from revgate_server import routes_user

    async def _ok_token(token: str):
        return None if token == "good-token" else "userToken 无效或已失效"

    async def _pw_login(engine, account: str, password: str):
        assert account == "me@example.com" and password == "secret-pass"
        return {"status": "ok", "token": "good-token"}

    class _FakeEngine:
        pass

    async def _launch():
        return _FakeEngine()

    async def _close(engine):
        return None

    async def _state(engine):
        return {"cookies": [], "origins": []}

    monkeypatch.setattr(routes_user, "deepseek_validate_token", _ok_token)
    monkeypatch.setattr(routes_user.dsb, "launch_login_page", _launch)
    monkeypatch.setattr(routes_user.dsb, "submit_password", _pw_login)
    monkeypatch.setattr(routes_user.dsb, "close_engine", _close)
    monkeypatch.setattr(routes_user.dsb, "get_storage_state", _state)

    _register(client, "carol")
    # 无效 token 拒绝
    bad = client.post("/api/me/deepseek/login", json={"user_token": "bad-token"})
    assert bad.status_code == 400
    # 邮箱密码绑定
    ok = client.post("/api/me/deepseek/login", json={"email": "me@example.com", "password": "secret-pass"})
    assert ok.status_code == 200, ok.text
    ch = ok.json()["channel"]
    assert ch["name"] == "deepseek-carol" and ch["type"] == "deepseek-web"
    assert ch["model_mapping"]["deepseek-chat"] == "web-deepseek-think"
    assert ch["config"]["user_token"] != "good-token"  # 返回给前端时打码
    assert ch["config"]["pow_wasm"] == "/app/data/sha3_wasm_bg.wasm"

    # 渠道确实归属 carol，且只有一条（重复绑定走更新）
    chans = client.get("/api/me/channels").json()["items"]
    assert len(chans) == 1
    again = client.post("/api/me/deepseek/login", json={"user_token": "good-token"})
    assert again.status_code == 200
    assert len(client.get("/api/me/channels").json()["items"]) == 1

    # carol 的令牌能看到的模型包含 deepseek-chat（映射键）
    key = client.post("/api/me/keys", json={"name": "carol-key"}).json()["key"]
    models = {m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
    assert "deepseek-chat" in models and "web-deepseek-think" in models

    # 另一个用户看不到这个渠道
    c2 = TestClient(app)
    _register(c2, "dave")
    key2 = c2.post("/api/me/keys", json={"name": "dave-key"}).json()["key"]
    models2 = {m["id"] for m in c2.get("/v1/models", headers={"Authorization": f"Bearer {key2}"}).json()["data"]}
    assert "deepseek-chat" not in models2


def test_cached_response_not_leaked_across_keys(app, client, admin_headers):
    """同样的提问，两个用户的 Key 不能命中对方的响应缓存。"""
    c1 = client
    _register(c1, "erin")
    c2 = TestClient(app)
    _register(c2, "frank")
    c1.post("/admin/api/channels", headers=admin_headers, json={"name": "shared-a", "type": "mock-echo", "models": ["m-cache"]})
    k1 = c1.post("/api/me/keys", json={"name": "e"}).json()["key"]
    k2 = c2.post("/api/me/keys", json={"name": "f"}).json()["key"]
    payload = {"model": "m-cache", "messages": [{"role": "user", "content": "same question"}]}
    r1 = c1.post("/v1/chat/completions", headers={"Authorization": f"Bearer {k1}"}, json=payload)
    assert r1.status_code == 200 and r1.headers.get("x-revgate-cache") != "hit"
    r2 = c2.post("/v1/chat/completions", headers={"Authorization": f"Bearer {k2}"}, json=payload)
    assert r2.status_code == 200 and r2.headers.get("x-revgate-cache") != "hit"


def test_admin_role_account_can_login_and_use_admin_api_with_cookie(app, client, admin_headers):
    _register(client, "boss")
    assert client.get("/api/me").json()["role"] == "user"
    # 普通用户的会话不能访问管理 API
    assert client.get("/admin/api/channels").status_code == 401
    uid = client.get("/api/me").json()["id"]
    # 管理员用 admin token 把该账号提为 admin
    r = client.post("/admin/api/keys", json={"name": "tmp"}, headers=admin_headers)
    assert r.status_code == 200
    r = client.patch(f"/admin/api/users/{uid}", headers=admin_headers, json={"role": "admin"})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    # 同一个 Cookie 会话现在可以走管理 API（不再需要输入管理口令）
    assert client.get("/api/me").json()["role"] == "admin"
    assert client.get("/admin/api/channels").status_code == 200
    assert client.get("/admin/api/users").status_code == 200
    # 重新登录时返回 role=admin（前端据此进入管理员视图）
    client.post("/api/auth/logout")
    login = _login(client, "boss", "password123")
    assert login.json()["role"] == "admin"
    assert client.get("/admin/api/overview").status_code == 200


def test_legacy_admin_auth_alias_removed(app, client):
    """v0.8.0 起登录只有一套入口 /api/auth/*；旧的 /admin/api/auth/* 别名移除。"""
    r = client.post("/admin/api/auth/register", json={"username": "alias-user", "email": "a@example.com", "password": "password123"})
    assert r.status_code == 404
    assert client.get("/admin/api/auth/captcha").status_code == 404


def test_console_unified_login_ui(client):
    """v0.8.0：登录卡片只有账号登录/注册，带图形验证码；管理员账号同样能进「我的 DeepSeek」。"""
    from pathlib import Path

    html = (Path(__file__).resolve().parent.parent / "apps/revgate-server/src/revgate_server/static/console.html").read_text(encoding="utf-8")
    assert 'data-mode="admin"' not in html
    assert 'auth/captcha' in html
    assert '/me/password' in html
    assert '/me/sessions' in html
    assert '"username或邮箱"' not in html
    assert 'const personal = path.startsWith("/me") || path.startsWith("/auth");' in html


def test_deepseek_qr_login_flow(app, client, monkeypatch):
    """扫码登录：start 出二维码 → poll pending → 扫完后读到 userToken → 自动绑定并返回 done。"""
    from revgate_server import routes_user

    state = {"token": "", "closed": False, "shots": 0}

    async def fake_launch():
        return {"page": object()}

    async def fake_shot(engine):
        state["shots"] += 1
        return "data:image/png;base64,AAAA"

    async def fake_read(engine):
        return state["token"]

    async def fake_close(sess):
        state["closed"] = True

    async def fake_validate(token):
        return None

    monkeypatch.setattr(routes_user, "_qr_launch", fake_launch)
    monkeypatch.setattr(routes_user, "_qr_screenshot", fake_shot)
    monkeypatch.setattr(routes_user, "_qr_read_token", fake_read)
    monkeypatch.setattr(routes_user, "_qr_close", fake_close)
    monkeypatch.setattr(routes_user, "deepseek_validate_token", fake_validate)

    _register(client, "qrcarol")
    r = client.post("/api/me/deepseek/qr/start")
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert r.json()["qr"].startswith("data:image/png;base64,")

    p1 = client.get(f"/api/me/deepseek/qr/{sid}")
    assert p1.status_code == 200 and p1.json()["status"] == "pending"

    # 别人拿不到这个会话
    c2 = TestClient(app)
    _register(c2, "qrdave")
    assert c2.get(f"/api/me/deepseek/qr/{sid}").status_code == 404

    # 模拟扫码确认后 localStorage 出现 userToken
    state["token"] = "tok-from-wechat-scan-1234567890"
    p2 = client.get(f"/api/me/deepseek/qr/{sid}")
    assert p2.status_code == 200 and p2.json()["status"] == "done"
    assert p2.json()["channel"]["type"] == "deepseek-web"
    assert state["closed"] is True
    chans = client.get("/api/me/channels").json()["items"]
    assert len(chans) == 1 and chans[0]["name"] == "deepseek-qrcarol"
    # 会话已被清理
    assert client.get(f"/api/me/deepseek/qr/{sid}").status_code == 404


def test_key_is_copyable_and_rotatable(app, client, admin_headers):
    """令牌列表返回完整 Key 供快捷复制；重置令牌后旧 Key 失效、新 Key 可用。"""
    _register(client, "copier")
    created = client.post("/api/me/keys", json={"name": "copy-me"}).json()
    raw, kid = created["key"], created["id"]
    items = client.get("/api/me/keys").json()["items"]
    assert items[0]["key"] == raw  # 列表里能拿到完整令牌用于复制
    client.post("/admin/api/channels", headers=admin_headers, json={"name": "copy-ch", "type": "mock-echo", "models": ["copy-model"]})
    h = {"Authorization": f"Bearer {raw}"}
    assert client.post("/v1/chat/completions", headers=h, json={"model": "copy-model", "messages": [{"role": "user", "content": "hi"}]}).status_code == 200
    # 重置
    rotated = client.post(f"/api/me/keys/{kid}/rotate").json()
    new_raw = rotated["key"]
    assert new_raw != raw and rotated["key_preview"] != created["key_preview"]
    assert client.post("/v1/chat/completions", headers=h, json={"model": "copy-model", "messages": [{"role": "user", "content": "hi"}]}).status_code == 401
    h2 = {"Authorization": f"Bearer {new_raw}"}
    assert client.post("/v1/chat/completions", headers=h2, json={"model": "copy-model", "messages": [{"role": "user", "content": "hi"}]}).status_code == 200
    # 管理员列表也能复制到明文
    admin_keys = client.get("/admin/api/keys", headers=admin_headers).json()["items"]
    assert any(k["id"] == kid and k["key"] == new_raw for k in admin_keys)
