"""v0.8.7 DeepSeek 图形验证码：发送短信前要求点图中目标（如「点击图中最小的红色球体」）。"""
from __future__ import annotations

import base64
import re


def _captcha(c):
    d = c.get("/api/auth/captcha").json()
    svg = base64.b64decode(d["image"].split(",", 1)[1]).decode("utf-8")
    code = "".join(re.findall(r"<text[^>]*>([^<]+)</text>", svg))
    return d["id"], code


def _login(c, name):
    c.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"})
    cid, code = _captcha(c)
    c.post("/api/auth/login", json={"username": name, "password": "password123", "captcha_id": cid, "captcha_code": code})


def test_captcha_round_then_sms_sent(client, monkeypatch):
    from revgate_server import routes_user

    _login(client, "capuser1")
    state = {"clicked": []}

    class _Engine:
        pass

    cap = {"prompt": "点击图中最小的红色球体", "image": "data:image/png;base64,AAAA"}

    async def fake_launch():
        return _Engine()

    async def fake_submit(engine, account, password):
        return {"status": "mfa"}

    async def fake_send(engine):
        return {"ok": False, "need_captcha": True, "captcha": cap, "message": "需要先完成图形验证"}

    async def fake_click(engine, x, y):
        state["clicked"].append((round(x, 3), round(y, 3)))
        if len(state["clicked"]) == 1:
            return {"status": "captcha", "captcha": cap}  # 第一下没点中
        return {"status": "ok"}

    async def fake_close(engine):
        return None

    monkeypatch.setattr(routes_user.dsb, "launch_login_page", fake_launch)
    monkeypatch.setattr(routes_user.dsb, "submit_password", fake_submit)
    monkeypatch.setattr(routes_user.dsb, "send_mfa_code", fake_send)
    monkeypatch.setattr(routes_user.dsb, "click_captcha_point", fake_click)
    monkeypatch.setattr(routes_user.dsb, "close_engine", fake_close)

    r = client.post("/api/me/deepseek/login", json={"account": "13800138000", "password": "pw"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["need_mfa"] is True and b["session_id"]
    assert b["captcha"]["prompt"] == "点击图中最小的红色球体"
    assert b["captcha"]["image"].startswith("data:image/png;base64,")
    sid = b["session_id"]

    # 第一次点：没点中，返回同一张验证码
    r1 = client.post("/api/me/deepseek/login/mfa/captcha", json={"session_id": sid, "x": 0.2, "y": 0.3})
    assert r1.status_code == 200 and r1.json()["need_captcha"] is True
    # 第二次点：通过
    r2 = client.post("/api/me/deepseek/login/mfa/captcha", json={"session_id": sid, "x": 0.72, "y": 0.46})
    assert r2.status_code == 200 and r2.json()["ok"] is True
    assert state["clicked"] == [(0.2, 0.3), (0.72, 0.46)]

    # 非法坐标
    bad = client.post("/api/me/deepseek/login/mfa/captcha", json={"session_id": sid, "x": 3, "y": 0.1})
    assert bad.status_code == 400
    bad2 = client.post("/api/me/deepseek/login/mfa/captcha", json={"session_id": "nope", "x": 0.1, "y": 0.1})
    assert bad2.status_code == 404

    # 重发：又要求图形验证 → 前端能拿到新验证码
    rr = client.post("/api/me/deepseek/login/mfa/resend", json={"session_id": sid})
    assert rr.status_code == 200 and rr.json()["need_captcha"] is True


def test_send_mfa_code_detects_captcha(monkeypatch):
    """deepseek_browser.send_mfa_code：点完「发送验证码」如果页面出现图形验证码，返回 need_captcha。"""
    from revgate_server import deepseek_browser as dsb

    async def fake_click(page, text):
        return text == "发送验证码"

    async def fake_read(engine):
        return {"prompt": "点击图中最小的红色球体", "image": "data:image/png;base64,AAAA", "bbox": {}}

    monkeypatch.setattr(dsb, "_click_button", fake_click)
    monkeypatch.setattr(dsb, "read_captcha", fake_read)

    class _Page:
        async def wait_for_timeout(self, ms):
            return None

        async def inner_text(self, sel):
            return "发送验证码 验证并登录"

    res = __import__("asyncio").run(dsb.send_mfa_code({"page": _Page()}))
    assert res["ok"] is False and res["need_captcha"] is True
    assert res["captcha"]["prompt"] == "点击图中最小的红色球体"
