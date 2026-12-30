"""v0.8.3 DeepSeek 登录态自动续期：保存账密（加密）→ token 过期自动重新登录并重试。"""
from __future__ import annotations

import json

import pytest

from revgate_core import Channel, secretbox


def test_secretbox_roundtrip_and_tamper():
    key = secretbox.derive_key("unit-test-secret")
    blob = secretbox.encrypt_text("my-password-密码", key)
    assert blob.startswith("enc:v1:")
    assert "my-password" not in blob
    assert secretbox.decrypt_text(blob, key) == "my-password-密码"
    assert secretbox.decrypt_text(blob, secretbox.derive_key("other")) is None
    assert secretbox.decrypt_text(blob[:-4] + "AAAA", key) is None
    assert secretbox.decrypt_text("not-encrypted", key) is None
    # 同一明文两次加密结果不同（随机 nonce）
    assert secretbox.encrypt_text("x", key) != secretbox.encrypt_text("x", key)


def test_load_secret_key_persists_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from revgate_server.deepseek_auth import load_secret_key

    monkeypatch.delenv("REVGATE_SECRET_KEY", raising=False)
    cfg = SimpleNamespace(database=SimpleNamespace(url=f"sqlite+aiosqlite:///{tmp_path / 'data' / 'x.db'}"))
    k1 = load_secret_key(cfg)
    k2 = load_secret_key(cfg)
    assert k1 == k2 and len(k1) == 32
    assert (tmp_path / "data" / ".secret_key").exists()
    monkeypatch.setenv("REVGATE_SECRET_KEY", "from-env")
    assert load_secret_key(cfg) == secretbox.derive_key("from-env")


@pytest.mark.asyncio
async def test_refresher_logs_in_and_writes_new_token(tmp_path, monkeypatch):
    from revgate_core import AppConfig, Database, DatabaseConfig
    from revgate_server import deepseek_auth
    from revgate_server.deepseek_auth import DeepSeekTokenRefresher, encrypt_password, load_secret_key

    cfg = AppConfig(
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'r.db'}"),
        watchdog={"enabled": False},
    )
    db = Database(cfg.database.url)
    await db.init()
    key = load_secret_key(cfg)
    async with db.session() as s:
        ch = Channel(
            name="ds",
            type="deepseek-web",
            config=json.dumps({
                "user_token": "old-token",
                "login_email": "me@example.com",
                "login_password": encrypt_password("pw-123", key),
            }),
            models='["deepseek-chat"]',
            healthy=False,
            fail_count=3,
            last_error="INVALID_TOKEN",
        )
        s.add(ch)
        await s.commit()
        cid = ch.id

    seen = {}

    async def fake_login(email, password):
        seen["email"] = email
        seen["password"] = password
        return "new-token"

    async def fake_validate(token):
        return None

    monkeypatch.setattr(deepseek_auth, "deepseek_password_login", fake_login)
    monkeypatch.setattr(deepseek_auth, "deepseek_validate_token", fake_validate)

    refresher = DeepSeekTokenRefresher(db, key)
    ok, info = await refresher.refresh(cid)
    assert ok and info == "refreshed"
    assert seen == {"email": "me@example.com", "password": "pw-123"}
    async with db.session() as s:
        ch2 = await s.get(Channel, cid)
        cfg2 = json.loads(ch2.config)
        assert cfg2["user_token"] == "new-token"
        assert cfg2["login_email"] == "me@example.com"  # 凭据保留
        assert ch2.healthy is True and ch2.fail_count == 0 and ch2.last_error is None
    await db.dispose()


@pytest.mark.asyncio
async def test_refresher_without_credentials_returns_no_credentials(tmp_path):
    from revgate_core import AppConfig, Database, DatabaseConfig
    from revgate_server.deepseek_auth import DeepSeekTokenRefresher

    cfg = AppConfig(
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'r2.db'}"),
        watchdog={"enabled": False},
    )
    db = Database(cfg.database.url)
    await db.init()
    async with db.session() as s:
        ch = Channel(name="ds2", type="deepseek-web", config=json.dumps({"user_token": "t"}), models='["x"]')
        s.add(ch)
        await s.commit()
        cid = ch.id
    refresher = DeepSeekTokenRefresher(db, secretbox.derive_key("k"))
    assert await refresher.refresh(cid) == (False, "no_credentials")
    await db.dispose()


def test_gateway_auto_refreshes_token_and_retries(client, make_channel, make_key):
    """token 过期 → 调 refresher 换新 token → 同渠道重试成功，客户端只看到最终 200。"""
    ch = make_channel("exp-1", "mock-expire", models=["exp-model"], config={"token": "old"})
    key = make_key("exp-key")
    svc = client.app.state.service
    db = client.app.state.db
    calls: list[int] = []

    async def refresher(channel_id: int):
        calls.append(channel_id)
        async with db.session() as s:
            c = await s.get(Channel, channel_id)
            cfg = json.loads(c.config)
            cfg["token"] = "fresh"
            c.config = json.dumps(cfg)
            c.healthy = True
            c.fail_count = 0
            await s.commit()
        return True, "refreshed"

    svc.token_refresher = refresher
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "exp-model", "messages": [{"role": "user", "content": "hi"}], "stream": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "hello after refresh"
    assert calls == [ch["id"]]
    # 渠道恢复健康
    rows = client.get("/admin/api/channels", headers={"X-Admin-Token": "test-admin-token"}).json()["items"]
    row = [c for c in rows if c["id"] == ch["id"]][0]
    assert row["healthy"] is True and row["fail_count"] == 0


def test_gateway_marks_failure_when_refresh_fails(client, make_channel, make_key):
    """续期失败（比如没存凭据）时：正常报错并计失败，不会卡死。"""
    make_channel("exp-2", "mock-expire", models=["exp-model"], config={"token": "old"})
    key = make_key("exp-key2")
    svc = client.app.state.service

    async def refresher(channel_id: int):
        return False, "no_credentials"

    svc.token_refresher = refresher
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "exp-model", "messages": [{"role": "user", "content": "hi"}], "stream": False},
    )
    assert r.status_code == 502
    assert "登出" in r.text or "userToken" in r.text


def test_watchdog_refreshes_expired_channel(client, make_channel):
    """看门狗巡检遇到 token 过期：先续期再重测，通过后恢复 healthy。"""
    ch = make_channel("exp-3", "mock-expire", models=["exp-model"], config={"token": "old"})
    wd = client.app.state.watchdog
    db = client.app.state.db

    async def refresher(channel_id: int):
        async with db.session() as s:
            c = await s.get(Channel, channel_id)
            cfg = json.loads(c.config)
            cfg["token"] = "fresh"
            c.config = json.dumps(cfg)
            await s.commit()
        return True, "refreshed"

    wd.token_refresher = refresher
    ok, msg = client.portal.call(wd.check_channel, ch["id"])
    assert ok is True and msg == "ok"
    rows = client.get("/admin/api/channels", headers={"X-Admin-Token": "test-admin-token"}).json()["items"]
    row = [c for c in rows if c["id"] == ch["id"]][0]
    assert row["healthy"] is True


def _captcha(c):
    import base64
    import re

    d = c.get("/api/auth/captcha").json()
    svg = base64.b64decode(d["image"].split(",", 1)[1]).decode("utf-8")
    code = "".join(re.findall(r"<text[^>]*>([^<]+)</text>", svg))
    return d["id"], code


def _login_user(c):
    c.post("/api/auth/register", json={"username": "binder", "email": "binder@example.com", "password": "password123"})
    cid, code = _captcha(c)
    c.post("/api/auth/login", json={"username": "binder", "password": "password123", "captcha_id": cid, "captcha_code": code})


def test_bind_with_password_saves_encrypted_credentials_and_masks_them(client, monkeypatch):
    """账密绑定：保存 login_email + 加密密码，接口返回里看不到密码密文，auto_refresh=True。"""
    from revgate_server import deepseek_auth, routes_user

    _login_user(client)

    class _FakeEngine:
        pass

    async def fake_launch():
        return _FakeEngine()

    async def fake_submit(engine, account, password):
        assert account == "ds@example.com" and password == "ds-secret"
        return {"status": "ok", "token": "tok-from-password"}

    async def fake_close(engine):
        return None

    async def fake_state(engine):
        return {"cookies": [], "origins": []}

    async def fake_validate(token):
        return None

    monkeypatch.setattr(routes_user.dsb, "launch_login_page", fake_launch)
    monkeypatch.setattr(routes_user.dsb, "submit_password", fake_submit)
    monkeypatch.setattr(routes_user.dsb, "close_engine", fake_close)
    monkeypatch.setattr(routes_user.dsb, "get_storage_state", fake_state)
    monkeypatch.setattr(routes_user, "deepseek_validate_token", fake_validate)
    r = client.post("/api/me/deepseek/login", json={"email": "ds@example.com", "password": "ds-secret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["method"] == "password"
    assert body["channel"]["auto_refresh"] is True
    assert "login_password" not in body["channel"]["config"]
    assert body["channel"]["config"]["user_token"] != "tok-from-password"  # 对外遮盖

    # 粘贴 token 方式重新绑定：保留原来的账密凭据（自动续期不丢）
    async def fake_validate2(token):
        return None

    monkeypatch.setattr(routes_user, "deepseek_validate_token", fake_validate2)
    r2 = client.post("/api/me/deepseek/login", json={"user_token": "pasted-token-1234567890"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["channel"]["auto_refresh"] is True

    # 数据库里确认：密文可解密回原密码，且 user_token 是新粘贴的
    import asyncio  # noqa: F401

    db = client.app.state.db

    async def read_cfg():
        async with db.session() as s:
            rows = (await s.execute(__import__("sqlalchemy").select(Channel))).scalars().all()
            return json.loads(rows[0].config)

    cfg = client.portal.call(read_cfg)
    assert cfg["user_token"] == "pasted-token-1234567890"
    assert cfg["login_account"] == "ds@example.com"
    assert cfg["login_password"].startswith("enc:v1:")

    # 管理端渠道列表也不暴露密码密文
    admin_row = client.get("/admin/api/channels", headers={"X-Admin-Token": "test-admin-token"}).json()["items"][0]
    assert admin_row["config"]["login_password"] == "***"


def test_parse_account_handles_phone_and_email():
    from revgate_server.deepseek_auth import parse_account

    assert parse_account("me@Example.com") == ("me@example.com", "")
    assert parse_account("13800138000") == ("", "13800138000")
    assert parse_account("+86 138-0013-8000") == ("", "13800138000")
    assert parse_account("8613800138000") == ("", "13800138000")


@pytest.mark.asyncio
async def test_password_login_sends_mobile_or_email(monkeypatch):
    import httpx

    from revgate_server import deepseek_auth

    captured = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured["json"] = json
            return httpx.Response(
                200,
                json={"code": 0, "data": {"biz_code": 0, "biz_data": {"user": {"token": "tk-new"}}}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(deepseek_auth.httpx, "AsyncClient", FakeClient)
    assert await deepseek_auth.deepseek_password_login("13800138000", "pw") == "tk-new"
    assert captured["json"]["mobile"] == "13800138000"
    assert captured["json"]["area_code"] == "+86"
    assert captured["json"]["email"] == ""
    assert await deepseek_auth.deepseek_password_login("me@example.com", "pw") == "tk-new"
    assert captured["json"]["email"] == "me@example.com"
    assert captured["json"]["mobile"] == ""


@pytest.mark.asyncio
async def test_password_login_wrong_password_gives_set_password_guide(monkeypatch):
    import httpx

    from revgate_server import deepseek_auth

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            return httpx.Response(
                200,
                json={"code": 0, "data": {"biz_code": 2, "biz_msg": "PASSWORD_OR_USER_NAME_IS_WRONG",
                                          "biz_toast": {"content": "密码错误或账户不存在，请检查后重试"}}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(deepseek_auth.httpx, "AsyncClient", FakeClient)
    with pytest.raises(deepseek_auth.DeepSeekLoginError) as ei:
        await deepseek_auth.deepseek_password_login("13800138000", "wrong")
    msg = str(ei.value)
    assert "忘记密码" in msg and "忘记密码" in msg and ei.value.status == 400


def test_bind_with_password_mfa_flow_and_state_saved(client, monkeypatch):
    """密码登录被 DeepSeek 要求短信二次验证：先返回 need_mfa + session_id，验证码通过后绑定成功并保存浏览器会话存档。"""
    from revgate_server import routes_user

    _login_user(client) if False else None
    c = client
    c.post("/api/auth/register", json={"username": "mfauser1", "email": "mfauser1@example.com", "password": "password123"})
    cid, code = _captcha(c)
    c.post("/api/auth/login", json={"username": "mfauser1", "password": "password123", "captcha_id": cid, "captcha_code": code})

    class _FakeEngine:
        pass

    calls = {"sent": 0}

    async def fake_launch():
        return _FakeEngine()

    async def fake_submit(engine, account, password):
        return {"status": "mfa"}

    async def fake_send(engine):
        calls["sent"] += 1
        return {"ok": True, "message": "ok"}

    async def fake_verify(engine, code):
        if code != "123456":
            return {"status": "error", "message": "验证码错误"}
        return {"status": "ok", "token": "tok-after-mfa"}

    async def fake_close(engine):
        return None

    async def fake_state(engine):
        return {"cookies": [{"name": "x"}], "origins": []}

    monkeypatch.setattr(routes_user.dsb, "launch_login_page", fake_launch)
    monkeypatch.setattr(routes_user.dsb, "submit_password", fake_submit)
    monkeypatch.setattr(routes_user.dsb, "send_mfa_code", fake_send)
    monkeypatch.setattr(routes_user.dsb, "verify_mfa_code", fake_verify)
    monkeypatch.setattr(routes_user.dsb, "close_engine", fake_close)
    monkeypatch.setattr(routes_user.dsb, "get_storage_state", fake_state)

    r = c.post("/api/me/deepseek/login", json={"account": "17398373128", "password": "pw-1"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["ok"] is False and b["need_mfa"] is True and b["session_id"]
    assert b["account_hint"] == "+86 173****3128"
    assert calls["sent"] == 1
    sid = b["session_id"]

    # 重发验证码
    rr = c.post("/api/me/deepseek/login/mfa/resend", json={"session_id": sid})
    assert rr.status_code == 200 and calls["sent"] == 2

    # 错验证码：400，会话保留
    bad = c.post("/api/me/deepseek/login/mfa", json={"session_id": sid, "code": "000000"})
    assert bad.status_code == 400
    assert sid in routes_user._PWD_SESSIONS

    # 正确验证码：绑定成功
    ok = c.post("/api/me/deepseek/login/mfa", json={"session_id": sid, "code": "123456"})
    assert ok.status_code == 200, ok.text
    out = ok.json()
    assert out["ok"] is True and out["method"] == "password"
    assert out["channel"]["auto_refresh"] is True
    assert out["channel"]["config"]["login_account"] == "17398373128"
    assert sid not in routes_user._PWD_SESSIONS

    # 会话存档落盘
    from revgate_server.deepseek_auth import load_state_file
    st = load_state_file(c.app.state.config, out["channel"]["id"])
    assert st and st["cookies"][0]["name"] == "x"

    # 会话用完即弃：再提交同 sid → 404
    again = c.post("/api/me/deepseek/login/mfa", json={"session_id": sid, "code": "123456"})
    assert again.status_code == 404


@pytest.mark.asyncio
async def test_refresher_prefers_browser_session_state(tmp_path, monkeypatch):
    """有浏览器会话存档时，先带存档刷新，拿到新 token 就写回，不再调账密登录接口。"""
    from revgate_core import AppConfig, Channel, Database, DatabaseConfig
    from revgate_server import deepseek_auth
    from revgate_server.deepseek_auth import DeepSeekTokenRefresher, encrypt_password, load_secret_key, save_state_file

    cfg = AppConfig(database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'r2.db'}"), watchdog={"enabled": False})
    db = Database(cfg.database.url)
    await db.init()
    key = load_secret_key(cfg)
    async with db.session() as s:
        ch = Channel(
            name="ds2",
            type="deepseek-web",
            config=json.dumps({"user_token": "old-t", "login_account": "17398373128", "login_password": encrypt_password("pw", key)}),
            models='["web-deepseek"]',
            healthy=False,
        )
        s.add(ch)
        await s.commit()
        cid = ch.id
    save_state_file(cfg, cid, {"cookies": [{"name": "a"}], "origins": []})

    async def fake_refresh_with_state(state, old_token):
        assert state and old_token == "old-t"
        return "new-t-from-browser", "ok"

    async def boom(*a, **k):
        raise AssertionError("不应回退到账密登录")

    monkeypatch.setattr(deepseek_auth.deepseek_browser, "refresh_with_state", fake_refresh_with_state)
    monkeypatch.setattr(deepseek_auth.deepseek_browser, "login_with_password", boom)
    monkeypatch.setattr(deepseek_auth, "deepseek_password_login", boom)

    ok, msg = await DeepSeekTokenRefresher(db, key, config=cfg, min_interval=0).refresh(cid)
    assert ok is True
    async with db.session() as s:
        ch = await s.get(Channel, cid)
        assert json.loads(ch.config)["user_token"] == "new-t-from-browser"
        assert ch.healthy is True
