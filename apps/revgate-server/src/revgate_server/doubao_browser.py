"""用无头 Chromium 打开豆包网页版登录弹层，截二维码给控制台扫码，扫完从浏览器 Cookie 里取登录态。

为什么要有它：豆包网页版没有公开的 OAuth / 开放登录，手工去 F12 复制 Cookie 太麻烦；
服务端直接开一个无头 Chromium（镜像里已装 chromium）打开 www.doubao.com/chat/，
把关掉下载弹窗后的登录弹层（豆包 / 飞书 App 扫码）截图给前端，用户用豆包 App 扫一下，
浏览器上下文里就会出现 ``sessionid`` Cookie，服务端把整段 doubao.com Cookie 读出来自动绑定渠道。
"""
from __future__ import annotations

import base64
import logging
import os
import shutil
from typing import Any

log = logging.getLogger("revgate.doubao_browser")

HOME_URL = "https://www.doubao.com/chat/"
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


async def _close_promo(page) -> None:
    """关掉首页偶尔弹出的「下载电脑版」营销弹窗（找带关闭语义的小按钮，拿不准就按坐标点一次）。"""
    try:
        await page.evaluate(
            """() => {
              const btns = [...document.querySelectorAll('button, [role=button]')];
              for (const b of btns) {
                const label = (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '');
                const r = b.getBoundingClientRect();
                if (r.width > 0 && r.width < 48 && r.height > 0 && r.height < 48 && /close|关闭/i.test(label)) {
                  b.click();
                }
              }
            }"""
        )
        await page.wait_for_timeout(600)
    except Exception:  # noqa: BLE001
        pass


async def _open_login_modal(page) -> bool:
    """点击右上角「登录」按钮打开登录弹层（二维码在弹层右侧）。"""
    for _ in range(3):
        try:
            state = await page.evaluate(
                """() => {
                  const visible = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                  const modal = document.querySelector('[data-testid="login_content"]');
                  if (modal && visible(modal)) return 'open';
                  const b = document.querySelector('[data-testid="to_login_button"]');
                  if (b && visible(b)) { b.click(); return 'clicked'; }
                  // 兜底：按文字找「登录」按钮
                  const els = [...document.querySelectorAll('button')].filter(e => (e.innerText || '').trim() === '登录' && visible(e));
                  if (els.length) { els[0].click(); return 'clicked'; }
                  return 'missing';
                }"""
            )
        except Exception:  # noqa: BLE001
            state = "error"
        if state == "open":
            return True
        if state == "clicked":
            await page.wait_for_timeout(2500)
            try:
                ok = await page.evaluate(
                    """() => { const m = document.querySelector('[data-testid="login_content"]'); if (!m) return false; const r = m.getBoundingClientRect(); return r.width > 0 && r.height > 0; }"""
                )
                if ok:
                    return True
            except Exception:  # noqa: BLE001
                pass
        else:
            await page.wait_for_timeout(1500)
    return False


async def _tick_agreement(page) -> None:
    """勾选「已阅读并同意」复选框（扫码确认后有的账号会校验，提前勾上避免卡住）。"""
    try:
        await page.evaluate(
            """() => {
              const modal = document.querySelector('[data-testid="login_content"]');
              if (!modal) return;
              const boxes = [...modal.querySelectorAll('[role=checkbox], input[type=checkbox], [class*=checkbox]')];
              if (boxes.length) {
                const b = boxes[0];
                const checked = b.getAttribute('aria-checked') === 'true' || b.checked;
                if (!checked) b.click();
                return;
              }
              // 兜底：点「已阅读并同意」文字左边的小圆圈
              const walker = document.createTreeWalker(modal, NodeFilter.SHOW_TEXT);
              let n;
              while ((n = walker.nextNode())) {
                if ((n.textContent || '').includes('已阅读并同意')) {
                  const p = n.parentElement && n.parentElement.parentElement;
                  if (p) { const r = p.getBoundingClientRect(); if (r.width > 0) p.dispatchEvent(new MouseEvent('click', { bubbles: true })); }
                  break;
                }
              }
            }"""
        )
    except Exception:  # noqa: BLE001
        pass


async def launch_login() -> dict[str, Any]:
    """启动无头 Chromium，打开豆包首页并弹出登录二维码。"""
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
        context = await browser.new_context(
            viewport={"width": 1280, "height": 860}, locale="zh-CN", user_agent=_UA
        )
        page = await context.new_page()
        await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(4000)
        await _close_promo(page)
        ok = await _open_login_modal(page)
        if ok:
            await page.wait_for_timeout(1500)
            await _tick_agreement(page)
            await page.wait_for_timeout(500)
        else:
            log.warning("doubao login modal not found; will show whole page screenshot")
        return {"pw": pw, "browser": browser, "context": context, "page": page}
    except Exception:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass
        raise


async def capture_qr(engine: dict[str, Any]) -> str | None:
    """截取登录弹层（优先只截弹层区域）。返回 data:image/png;base64,...。"""
    page = engine.get("page")
    if page is None:
        return None
    try:
        rect = await page.evaluate(
            """() => {
              const m = document.querySelector('[data-testid="login_content"]');
              if (!m) return null;
              const r = m.getBoundingClientRect();
              if (r.width < 200 || r.height < 200) return null;
              return { x: r.x, y: r.y, width: r.width, height: r.height };
            }"""
        )
        clip = None
        if isinstance(rect, dict):
            pad = 8
            clip = {
                "x": max(0, float(rect["x"]) - pad),
                "y": max(0, float(rect["y"]) - pad),
                "width": float(rect["width"]) + pad * 2,
                "height": float(rect["height"]) + pad * 2,
            }
        png = await page.screenshot(clip=clip) if clip else await page.screenshot()
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    except Exception:  # noqa: BLE001
        return None


async def read_cookie_header(engine: dict[str, Any]) -> str:
    """扫完码后从浏览器上下文读豆包登录 Cookie；没登录返回空串。"""
    context = engine.get("context")
    if context is None:
        return ""
    try:
        cookies = await context.cookies()
    except Exception:  # noqa: BLE001
        return ""
    doubao = [c for c in cookies if "doubao.com" in str(c.get("domain") or "")]
    sid = next((c for c in doubao if c.get("name") == "sessionid" and str(c.get("value") or "")), None)
    if sid is None or len(str(sid.get("value"))) < 8:
        return ""
    parts = []
    seen: set[str] = set()
    for c in doubao:
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        if not name or not val or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={val}")
    return "; ".join(parts)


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
