"""用无头 Chromium 走 DeepSeek 网页版的「密码登录 → 短信二次验证」，以及登录态刷新。

背景：
- 直接调 iOS 接口 /api/v0/users/login（随机 device_id）会被风控：``RISK_DEVICE_DETECTED``；
- 真实浏览器打开 chat.deepseek.com/sign_in →「密码登录」填账号密码，DeepSeek 会返回
  ``MFA_VERIFICATION_CODE_REQUIRED``，页面弹出「验证账号」弹层，点「发送验证码」→ 收短信 → 填 6 位码 →「验证并登录」；
- 登录成功后 localStorage.userToken 有值，同时把浏览器 storage_state（cookies + localStorage）存下来，
  token 过期时可以用同一份会话重新打开站点，或免/少验证再登录。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shutil
from typing import Any

log = logging.getLogger("revgate.deepseek_browser")

SIGN_IN_URL = "https://chat.deepseek.com/sign_in"
HOME_URL = "https://chat.deepseek.com/"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


def _chromium_path() -> str | None:
    return (
        os.environ.get("REVGATE_CHROMIUM_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )


async def _launch(storage_state: dict | None = None) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-zygote"],
    }
    exe = _chromium_path()
    if exe:
        kwargs["executable_path"] = exe
    try:
        browser = await pw.chromium.launch(**kwargs)
        ctx_kwargs: dict[str, Any] = {
            "viewport": {"width": 1100, "height": 820},
            "locale": "zh-CN",
            "user_agent": _UA,
        }
        if storage_state:
            ctx_kwargs["storage_state"] = storage_state
        context = await browser.new_context(**ctx_kwargs)
        return {"pw": pw, "browser": browser, "context": context}
    except Exception:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass
        raise


async def close_engine(engine: dict[str, Any] | None) -> None:
    if not engine or engine.get("closed"):
        return
    engine["closed"] = True
    for key in ("context", "browser"):
        obj = engine.get(key)
        if obj is not None:
            try:
                await obj.close()
            except Exception:  # noqa: BLE001
                pass
    pw = engine.get("pw")
    if pw is not None:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass


async def read_user_token(page) -> str:
    """读 localStorage.userToken（JSON 包装 {"value": "<token>" | null}）。"""
    try:
        raw = await page.evaluate(
            "() => { try { return window.localStorage.getItem('userToken') || ''; } catch (e) { return ''; } }"
        )
    except Exception:  # noqa: BLE001
        return ""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError:
            return ""
        val = obj.get("value") if isinstance(obj, dict) else None
        return str(val or "").strip()
    return raw


async def _wait_token(page, seconds: float = 8.0) -> str:
    loops = max(1, int(seconds / 0.5))
    for _ in range(loops):
        tok = await read_user_token(page)
        if len(tok) >= 20:
            return tok
        await page.wait_for_timeout(500)
    return ""


async def _click_button(page, text: str) -> bool:
    try:
        return bool(
            await page.evaluate(
                """(t) => {
                  const els = [...document.querySelectorAll('div.ds-button, button')]
                    .filter(e => (e.innerText || '').trim() === t);
                  if (els.length) { els[0].click(); return true; }
                  return false;
                }""",
                text,
            )
        )
    except Exception:  # noqa: BLE001
        return False


async def launch_login_page(storage_state: dict | None = None) -> dict[str, Any]:
    """启动浏览器并切到「密码登录」表单。"""
    engine = await _launch(storage_state)
    page = await engine["context"].new_page()
    engine["page"] = page
    await page.goto(SIGN_IN_URL, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(2500)
    # 登录页默认是手机号+验证码；「密码登录」是个 div.ds-button，点了之后换成 手机号/邮箱 + 密码 表单
    await page.locator('div.ds-button:has-text("密码登录")').first.click(force=True)
    await page.wait_for_timeout(1200)
    return engine


def _login_error_text(block: dict[str, Any]) -> str:
    msg = str(block.get("biz_msg") or "")
    toast = block.get("biz_toast") or {}
    toast_text = str((toast or {}).get("content") or "") if isinstance(toast, dict) else ""
    joined = f"{msg} {toast_text}"
    if "PASSWORD_OR_USER_NAME_IS_WRONG" in joined or "密码错误" in joined:
        return (
            "账号或密码不对。如果你平时是短信验证码 / 微信扫码登录、还没设过密码："
            "请到 chat.deepseek.com 登录页 →「密码登录」→「忘记密码」用验证码设一个密码后，再用「手机号 + 该密码」绑定"
        )
    if "RISK_DEVICE_DETECTED" in joined:
        return "DeepSeek 风控拦截了本次登录（RISK_DEVICE_DETECTED），请重试一次"
    return f"DeepSeek 登录失败: {msg or toast_text or '未知错误'}"


async def submit_password(engine: dict[str, Any], account: str, password: str) -> dict[str, Any]:
    """填账号密码并点登录。返回 {"status": "ok"|"mfa"|"error", ...}。"""
    page = engine["page"]
    try:
        await page.locator("input[type=text]").first.fill(account)
        await page.locator("input[type=password]").first.fill(password)
        async with page.expect_response(lambda r: "/users/login" in r.url, timeout=25000) as ri:
            clicked = await _click_button(page, "登录")
            if not clicked:
                return {"status": "error", "message": "没找到登录按钮（页面结构可能变了）"}
        resp = await ri.value
        data = json.loads(await resp.text())
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "message": f"提交登录失败: {e}"}

    block = data.get("data") or {}
    biz_code = block.get("biz_code", 0)
    biz_msg = str(block.get("biz_msg") or "")
    if biz_code == 0 and data.get("code", 0) == 0:
        tok = await _wait_token(page, 8)
        if tok:
            return {"status": "ok", "token": tok}
        return {"status": "error", "message": "登录返回成功但没有拿到 userToken"}
    if biz_code == 14 or "MFA" in biz_msg:
        return {"status": "mfa"}
    return {"status": "error", "message": _login_error_text(block)}


_CAPTCHA_PROMPT_HINTS = ("点击图中", "请依次", "依次点击", "点击图", "点击下方")


async def read_captcha(engine: dict[str, Any]) -> dict[str, Any] | None:
    """页面若弹出了图形验证码（「点击图中最小的红色球体」这类），截图并返回 {prompt, bbox, image(dataURL)}。"""
    page = engine.get("page")
    if page is None:
        return None
    try:
        info = await page.evaluate(
            """() => {
              const vis = [];
              for (const e of document.querySelectorAll('img')) {
                const r = e.getBoundingClientRect();
                if (r.width >= 100 && r.height >= 50 && r.x >= 0 && r.y >= 0) {
                  vis.push({x: r.x, y: r.y, w: r.width, h: r.height});
                }
              }
              if (!vis.length) return null;
              vis.sort((a, b) => b.w * b.h - a.w * a.h);
              const body = document.body.innerText || '';
              let prompt = '';
              for (const line of body.split('\n')) {
                const t = line.trim();
                if (t && (t.includes('点击图中') || t.includes('请依次') || t.includes('依次点击') || t.includes('点击图'))) {
                  prompt = t; break;
                }
              }
              return prompt ? {bbox: vis[0], prompt} : null;
            }"""
        )
    except Exception:  # noqa: BLE001
        return None
    if not info:
        return None
    b = info.get("bbox") or {}
    try:
        png = await page.screenshot(
            clip={"x": b["x"], "y": b["y"], "width": b["w"], "height": b["h"]}
        )
    except Exception:  # noqa: BLE001
        return None
    return {
        "prompt": str(info.get("prompt") or ""),
        "bbox": b,
        "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
    }


async def click_captcha_point(engine: dict[str, Any], nx: float, ny: float) -> dict[str, Any]:
    """在图形验证码上按相对坐标（0~1，相对图片宽高）点一下。

    返回 {"status": "ok"}（验证通过，短信已发）/ {"status": "captcha", "captcha": ...}（还有下一张或点错了，需再点）
    / {"status": "gone"}（验证码已经不在页面上）/ {"status": "error", "message": ...}
    """
    page = engine.get("page")
    if page is None:
        return {"status": "error", "message": "浏览器页面不存在"}
    try:
        info = await page.evaluate(
            """() => {
              const vis = [];
              for (const e of document.querySelectorAll('img')) {
                const r = e.getBoundingClientRect();
                if (r.width >= 100 && r.height >= 50 && r.x >= 0 && r.y >= 0) {
                  vis.push({x: r.x, y: r.y, w: r.width, h: r.height});
                }
              }
              if (!vis.length) return null;
              vis.sort((a, b) => b.w * b.h - a.w * a.h);
              return vis[0];
            }"""
        )
    except Exception:  # noqa: BLE001
        info = None
    if not info:
        return {"status": "gone"}
    try:
        x = float(info["x"]) + min(max(float(nx), 0.0), 1.0) * float(info["w"])
        y = float(info["y"]) + min(max(float(ny), 0.0), 1.0) * float(info["h"])
        await page.mouse.click(x, y)
        await page.wait_for_timeout(1800)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "message": f"点击验证码失败: {e}"}
    cap = await read_captcha(engine)
    if cap:
        return {"status": "captcha", "captcha": cap}
    text = ""
    try:
        text = await page.inner_text("body")
    except Exception:  # noqa: BLE001
        pass
    for kw in ("频繁", "稍后再试", "失败", "错误"):
        if kw in text:
            return {"status": "error", "message": f"图形验证通过，但短信可能没发出（页面提示含「{kw}」）"}
    return {"status": "ok"}


async def send_mfa_code(engine: dict[str, Any]) -> dict[str, Any]:
    """点「发送验证码」让 DeepSeek 发短信；若弹出图形验证码，返回 need_captcha 让前端来点。"""
    page = engine["page"]
    clicked = await _click_button(page, "发送验证码")
    if not clicked:
        return {"ok": False, "message": "没找到「发送验证码」按钮"}
    # 点完之后图形验证码/成功提示都可能晚一两秒才渲染：轮询最多 8 秒再下结论
    cap = None
    text = ""
    for _ in range(10):
        await page.wait_for_timeout(800)
        cap = await read_captcha(engine)
        if cap:
            break
        try:
            text = await page.inner_text("body")
        except Exception:  # noqa: BLE001
            text = ""
        if "秒后重发" in text or "已发送至" in text or "已发送到" in text:
            return {"ok": True, "message": "验证码已发送"}
    if cap:
        return {"ok": False, "need_captcha": True, "captcha": cap, "message": "需要先完成图形验证"}
    for kw in ("频繁", "稍后再试", "失败", "错误"):
        if kw in text:
            return {"ok": False, "message": f"发送验证码可能失败（页面提示含「{kw}」）"}
    return {"ok": True, "message": "验证码已发送（若手机没收到，请点「重新发送」）"}


async def verify_mfa_code(engine: dict[str, Any], code: str) -> dict[str, Any]:
    """在「验证账号」弹层里填 6 位短信验证码并提交。"""
    page = engine["page"]
    try:
        inp = page.locator('input[placeholder="请输入验证码"]').first
        await inp.fill(code.strip())
        clicked = await _click_button(page, "验证并登录")
        if not clicked:
            return {"status": "error", "message": "没找到「验证并登录」按钮"}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "message": f"填写验证码失败: {e}"}
    tok = await _wait_token(page, 10)
    if tok:
        return {"status": "ok", "token": tok}
    text = ""
    try:
        text = await page.inner_text("body")
    except Exception:  # noqa: BLE001
        pass
    if "错误" in text or "过期" in text:
        return {"status": "error", "message": "验证码错误或已过期，请重新获取"}
    return {"status": "error", "message": "验证码验证失败，请重试或重新发送"}


async def get_storage_state(engine: dict[str, Any]) -> dict[str, Any]:
    try:
        return await engine["context"].storage_state()
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# 自动续期用：带着保存的浏览器会话重新打开站点 / 重新登录
# ---------------------------------------------------------------------------

async def refresh_with_state(storage_state: dict[str, Any], old_token: str) -> tuple[str | None, str]:
    """用保存的 storage_state（cookies + localStorage）打开 chat.deepseek.com，看能否拿到新 userToken。"""
    engine = None
    try:
        engine = await _launch(storage_state or None)
        page = await engine["context"].new_page()
        engine["page"] = page
        await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(4000)
        tok = await read_user_token(page)
        if tok and tok != old_token:
            return tok, "refreshed"
        if tok:
            return None, "token_not_renewed"
        return None, "no_token"
    except Exception as e:  # noqa: BLE001
        return None, f"browser_error: {e}"
    finally:
        await close_engine(engine)


async def login_with_password(
    storage_state: dict[str, Any] | None, account: str, password: str
) -> dict[str, Any]:
    """用密码在浏览器里重新登录（可能直接成功，或需要短信验证 MFA）。"""
    engine = None
    try:
        engine = await launch_login_page(storage_state)
        res = await submit_password(engine, account, password)
        if res.get("status") == "ok":
            state = await get_storage_state(engine)
            return {"status": "ok", "token": res.get("token"), "state": state}
        return res
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "message": f"浏览器登录异常: {e}"}
    finally:
        await close_engine(engine)
