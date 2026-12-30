"""v0.8.8 图形验证码加载慢/无提示文案时不再误报「已发送」，点完等短信发出再判定通过。"""
from __future__ import annotations

import asyncio

from revgate_server import deepseek_browser as dsb

CAP = {"prompt": "点击图中最小的红色长方体", "image": "data:image/png;base64,AAAA", "bbox": {}}


class _FakePage:
    def __init__(self, texts, captcha_after=None, bbox=None):
        self.texts = list(texts)
        self.i = 0
        self.captcha_after = captcha_after  # 第几次 read_captcha 之后返回验证码
        self.calls = 0
        self.clicked = []
        self.bbox = bbox
        self.mouse = self

    async def wait_for_timeout(self, ms):
        return None

    async def inner_text(self, sel):
        t = self.texts[min(self.i, len(self.texts) - 1)]
        self.i += 1
        return t

    async def screenshot(self, clip=None):
        return b"PNGDATA"

    async def click(self, x, y):
        self.clicked.append((x, y))


def test_send_mfa_code_waits_for_late_captcha(monkeypatch):
    """验证码图片在点击「发送验证码」后十几秒才渲染出来，也要识别为 need_captcha，而不是误报已发送。"""
    page = _FakePage(["发送验证码 验证并登录"])
    state = {"n": 0}

    async def fake_click(p, text):
        return text == "发送验证码"

    async def fake_read(engine):
        state["n"] += 1
        if state["n"] < 15:  # 前 14 秒还没加载出来
            return None
        return CAP

    monkeypatch.setattr(dsb, "_click_button", fake_click)
    monkeypatch.setattr(dsb, "read_captcha", fake_read)

    res = asyncio.run(dsb.send_mfa_code({"page": page}))
    assert res["ok"] is False and res.get("need_captcha") is True
    assert res["captcha"] is CAP


def test_send_mfa_code_returns_sent_when_page_confirms(monkeypatch):
    texts = ["发送验证码 验证并登录", "56 秒后重发 验证码已发送至 +86 173****3128"]
    page = _FakePage(texts)

    async def fake_click(p, text):
        return text == "发送验证码"

    async def fake_read(engine):
        return None

    monkeypatch.setattr(dsb, "_click_button", fake_click)
    monkeypatch.setattr(dsb, "read_captcha", fake_read)

    res = asyncio.run(dsb.send_mfa_code({"page": page}))
    assert res["ok"] is True


def test_send_mfa_code_countdown_not_clickable(monkeypatch):
    page = _FakePage(["发送验证码 验证并登录 32 秒后重发 验证码已发送至 +86"])

    async def fake_click(p, text):
        return False

    monkeypatch.setattr(dsb, "_click_button", fake_click)

    res = asyncio.run(dsb.send_mfa_code({"page": page}))
    assert res["ok"] is False and "32" in res["message"]


def test_read_captcha_without_prompt_text(monkeypatch):
    """提示文案还没渲染出来时，只要可见验证码图片在就返回 captcha（prompt 可留空）。"""
    bbox = {"x": 403, "y": 323, "w": 294, "h": 147}
    page = _FakePage(["验证账号 验证并登录"], bbox=bbox)
    page.evaluate = lambda js: _async(bbox)

    cap = asyncio.run(dsb.read_captcha({"page": page}))
    assert cap is not None
    assert cap["prompt"] == ""
    assert cap["image"].startswith("data:image/png;base64,")


def _async(v):
    async def _f():
        return v

    return _f()


def test_click_captcha_point_next_captcha_then_sent(monkeypatch):
    bbox = {"x": 100, "y": 100, "w": 200, "h": 100}
    page = _FakePage(["验证账号", "验证账号 发送验证码"])
    page.evaluate = lambda js: _async(bbox)

    state = {"reads": 0}

    async def fake_read(engine):
        state["reads"] += 1
        if state["reads"] == 1:
            return CAP  # 点完又弹一张（没点中/下一道）
        return None

    monkeypatch.setattr(dsb, "read_captcha", fake_read)

    r1 = asyncio.run(dsb.click_captcha_point({"page": page}, 0.5, 0.5))
    assert r1["status"] == "captcha"
    assert page.clicked and page.clicked[-1] == (200.0, 150.0)

    # 第二次点：没有新验证码，页面随后出现「已发送至」→ ok
    texts = ["验证账号", "验证账号", "验证码已发送至 +86 173****3128 56 秒后重发"]
    page2 = _FakePage(texts)
    page2.evaluate = lambda js: _async(bbox)

    async def fake_read2(engine):
        return None

    monkeypatch.setattr(dsb, "read_captcha", fake_read2)
    r2 = asyncio.run(dsb.click_captcha_point({"page": page2}, 0.5, 0.5))
    assert r2["status"] == "ok"
