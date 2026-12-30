"""v0.8.0 登录体系：邮箱注册、图形验证码、邮箱/用户名登录、会话设备管理、改密踢会话、限流。"""
from __future__ import annotations

import base64
import re

from fastapi.testclient import TestClient


def _captcha(c: TestClient) -> tuple[str, str]:
    r = c.get("/api/auth/captcha")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["image"].startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(d["image"].split(",", 1)[1]).decode("utf-8")
    code = "".join(re.findall(r"<text[^>]*>([^<]+)</text>", svg))
    assert len(code) == 4, svg
    return d["id"], code


def _register(c: TestClient, username: str, email: str, password: str = "password123"):
    return c.post("/api/auth/register", json={"username": username, "email": email, "password": password})


def _login(c: TestClient, account: str, password: str):
    cid, code = _captcha(c)
    return c.post(
        "/api/auth/login",
        json={"username": account, "password": password, "captcha_id": cid, "captcha_code": code},
    )


def test_register_requires_valid_email_and_duplicate_email_rejected(app, client):
    assert _register(client, "user1", "").status_code == 400
    assert _register(client, "user1", "not-an-email").status_code == 400
    r = _register(client, "user1", "U1@Example.com")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["email"] == "u1@example.com" and body["role"] == "user"
    # 注册即默认审批通过，直接有会话
    me = client.get("/api/me")
    assert me.status_code == 200 and me.json()["email"] == "u1@example.com"
    # 邮箱唯一（大小写不敏感）
    c2 = TestClient(app)
    assert _register(c2, "user2", "u1@example.com").status_code == 400
    # 用户名唯一
    assert _register(c2, "user1", "other@example.com").status_code == 400


def test_login_requires_captcha_single_use_and_supports_email(app, client):
    assert _register(client, "alice", "alice@example.com").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200

    # 缺验证码
    r = client.post("/api/auth/login", json={"username": "alice", "password": "password123"})
    assert r.status_code == 400 and "验证码" in r.json()["detail"]

    # 错误验证码
    cid, code = _captcha(client)
    wrong = "ZZZZ" if code != "ZZZZ" else "YYYY"
    r = client.post("/api/auth/login", json={"username": "alice", "password": "password123", "captcha_id": cid, "captcha_code": wrong})
    assert r.status_code == 400

    # 验证码一次性：同一 id 第二次用应失败
    cid, code = _captcha(client)
    ok = client.post("/api/auth/login", json={"username": "alice", "password": "password123", "captcha_id": cid, "captcha_code": code.lower()})
    assert ok.status_code == 200 and ok.json()["username"] == "alice"
    client.post("/api/auth/logout")
    reuse = client.post("/api/auth/login", json={"username": "alice", "password": "password123", "captcha_id": cid, "captcha_code": code})
    assert reuse.status_code == 400

    # 邮箱登录（大小写不敏感）
    r = _login(client, "ALICE@example.com", "password123")
    assert r.status_code == 200 and r.json()["username"] == "alice"


def test_login_rate_limit_after_repeated_failures(app, client):
    assert _register(client, "ratelimit", "ratelimit@example.com").status_code == 200
    client.post("/api/auth/logout")
    for _ in range(5):
        r = _login(client, "ratelimit", "wrong-password")
        assert r.status_code == 401
    # 第 6 次即使密码正确也被限流
    r = _login(client, "ratelimit", "password123")
    assert r.status_code == 429 and "登录失败次数过多" in r.json()["detail"]


def test_sessions_list_revoke_others_and_change_password(app, client):
    assert _register(client, "multi", "multi@example.com").status_code == 200
    c2 = TestClient(app)
    assert _login(c2, "multi", "password123").status_code == 200
    c3 = TestClient(app)
    assert _login(c3, "multi@example.com", "password123").status_code == 200

    items = client.get("/api/me/sessions").json()["items"]
    assert len(items) == 3
    assert sum(1 for x in items if x["current"]) == 1
    assert all(x["user_agent"] is not None for x in items)

    # 退出其他设备后，另外两个客户端失效，当前仍可用
    r = client.post("/api/me/sessions/revoke-others")
    assert r.status_code == 200 and r.json()["revoked"] == 2
    assert c2.get("/api/me").status_code == 401
    assert c3.get("/api/me").status_code == 401
    assert client.get("/api/me").status_code == 200

    # 修改密码：原密码错误被拒；正确则旧密码失效、其他会话被踢
    assert client.post("/api/me/password", json={"old_password": "bad", "new_password": "newpassword123"}).status_code == 400
    assert _login(c2, "multi", "password123").status_code == 200
    r = client.post("/api/me/password", json={"old_password": "password123", "new_password": "newpassword123"})
    assert r.status_code == 200
    assert c2.get("/api/me").status_code == 401  # 其他会话被踢
    assert client.get("/api/me").status_code == 200  # 当前会话保留
    assert _login(c3, "multi", "password123").status_code == 401
    assert _login(c3, "multi", "newpassword123").status_code == 200


def test_admin_reset_password_and_disable_revoke_sessions(app, client, admin_headers):
    assert _register(client, "target", "target@example.com").status_code == 200
    uid = client.get("/api/me").json()["id"]
    # 管理员重置密码 → 旧会话立刻失效，旧密码不能登录，新密码可以
    r = client.patch(f"/admin/api/users/{uid}", headers=admin_headers, json={"password": "resetpass123"})
    assert r.status_code == 200 and r.json()["password_changed"] is True
    assert client.get("/api/me").status_code == 401
    c2 = TestClient(app)
    assert _login(c2, "target", "password123").status_code == 401
    assert _login(c2, "target", "resetpass123").status_code == 200
    # 管理员用户列表带邮箱
    users = c2.get("/admin/api/users", headers=admin_headers).json()["items"]
    t = next(u for u in users if u["username"] == "target")
    assert t["email"] == "target@example.com"
    # 停用后现有会话失效
    assert c2.patch(f"/admin/api/users/{uid}", headers=admin_headers, json={"enabled": False}).status_code == 200
    assert c2.get("/api/me").status_code == 401
