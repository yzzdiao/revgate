"""豆包网页版（www.doubao.com）逆向适配器 —— RevGate 的「网页会话型」渠道。

协议要点（按 2026 年社区实测的公开行为规格独立实现）：

1. 鉴权：网页版登录态 Cookie（至少含 ``sessionid``；建议连同 ``ttwid``、``passport_csrf_token``
   一起从浏览器复制整段 Cookie）。有 ``passport_csrf_token`` 时同时放进
   ``x-tt-passport-csrf-token`` 请求头。
2. 入口：``POST /samantha/chat/completion``，查询参数带一套网页端固定指纹
   （aid / device_id / web_id / tea_uuid / version_code / pc_version / samantha_web / fp 等），
   有 ``msToken`` 时一并带上（空或伪造的 msToken 反而会触发限流）。
3. 请求体是明文 JSON：``messages[0].content = "{\\"text\\": \\"<prompt>\\"}"``（content_type=2001），
   ``completion_option.use_deep_think`` 控制是否开深度思考。
4. 响应是 SSE：``event: message``（少数为 ``json``），``data`` 为 ``{event_type, event_data}``：
   - ``2001`` CMPL：正文块，``event_data.message.content_type`` 区分
     ``10000 / 2001 / 1``（正文 ``content.text``）、``2008``（思考 ``content.think`` + 可能带 ``content.text``）、
     ``10040``（思考块 ``content.think``）；
   - ``2003`` FIN：结束；``2005`` ERR：上游报错；``event: gateway-error``：网关级鉴权/风控错误。
5. 多轮：把完整历史拼成一段 prompt（``flatten_messages``）发给上游，单轮无状态。

限制（如实标注）：
- 原生不支持 OpenAI function calling；由网关 ``revgate_core.toolcall`` 做提示词模拟。
- 依赖浏览器 Cookie，登录态会过期；过期/风控（如 ``710012001`` 登录已过期、``710022004`` 验证码）
  会在 ``last_error`` 里给出「到控制台重新粘贴 Cookie」的中文提示。
- 心跳 ``test()`` 默认只做 Cookie 格式体检，不发消息（避免经看门狗反复在账号里留下对话）；
  需要真联网探活时在渠道配置里填 ``test_prompt``。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from revgate_core.adapter import Adapter, AdapterError, ChatRequest, Delta, register_adapter

from .session import flatten_messages

log = logging.getLogger("revgate.adapters.doubao_web")

DEFAULT_BASE_URL = "https://www.doubao.com"
COMPLETION_PATH = "/samantha/chat/completion"

DEFAULT_MODEL_PRESETS: dict[str, dict[str, Any]] = {
    "doubao-web": {"deep_think": False},
    "doubao-web-think": {"deep_think": True},
}

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

# 网页端固定指纹参数（与网页端请求保持一致，避免被风控识别成脚本）
DEFAULT_VERSION_CODE = "20800"
DEFAULT_PC_VERSION = "2.1.7"
DEFAULT_CHROMIUM_VERSION = "136"
DEFAULT_PROMPT_CHARS = 30000

_AUTH_HINTS = (
    "登录已过期",
    "登录失效",
    "未登录",
    "sessionid",
    "session expired",
    "not login",
    "unauthorized",
    "invalid session",
    "710012001",
)
LOGIN_EXPIRED_HINT = (
    "doubao-web 渠道登录态已失效：请到控制台「我的豆包」重新粘贴豆包网页版 Cookie（必须含 sessionid）后再试"
)
_RISK_HINT = "doubao-web 触发豆包风控/验证码（710022004）：请降低频率，稍后在浏览器重新登录并更新 Cookie"


def parse_cookie(cookie: str) -> dict[str, str]:
    """把浏览器里复制的整段 Cookie 头解析成 dict。"""
    out: dict[str, str] = {}
    for part in str(cookie or "").split(";"):
        if "=" not in part:
            continue
        k, _, v = part.partition("=")
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def is_auth_error(message: str) -> bool:
    low = (message or "").lower()
    return any(h.lower() in low for h in _AUTH_HINTS)


def _content_of(msg: dict[str, Any]) -> dict[str, Any]:
    raw = msg.get("content")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {"text": raw}
    return {}


def parse_event(data: dict[str, Any]) -> tuple[str, list[Delta], str | None]:
    """解析一条 samantha SSE 事件。

    返回 ``(kind, deltas, error)``：kind ∈ {"delta", "done", "ignore"}；
    error 非空表示上游报错（由调用方决定是否当 AdapterError 抛出）。
    """
    event_type = data.get("event_type", 0)
    try:
        event_type = int(event_type)
    except (TypeError, ValueError):
        event_type = 0
    event_data = data.get("event_data", {})
    if isinstance(event_data, str):
        try:
            event_data = json.loads(event_data)
        except ValueError:
            event_data = {}
    if not isinstance(event_data, dict):
        event_data = {}

    if event_type == 2005:  # ERR
        detail = event_data or data.get("error_msg") or data.get("message") or "unknown error"
        return "done", [], f"doubao-web 上游返回错误事件: {str(detail)[:300]}"
    if event_type == 2003:  # FIN
        return "done", [], None
    if event_type not in (2001, 0):
        return "ignore", [], None

    msg = event_data.get("message")
    if isinstance(msg, str):
        try:
            msg = json.loads(msg)
        except ValueError:
            msg = {}
    if not isinstance(msg, dict) or not msg:
        return "ignore", [], None

    # reply_id == "0" 是用户消息回显，不是助手回复
    if str(msg.get("reply_id") or "") == "0":
        return "ignore", [], None

    content_type = msg.get("content_type", 0)
    try:
        content_type = int(content_type)
    except (TypeError, ValueError):
        content_type = 0
    content = _content_of(msg)
    text = content.get("text") if isinstance(content.get("text"), str) else ""
    think = content.get("think") if isinstance(content.get("think"), str) else ""

    deltas: list[Delta] = []
    if content_type in (1, 2001, 10000, 2003):
        if text:
            deltas.append(Delta(content=text))
    elif content_type == 2008:  # 思考链 / 深度思考里夹带的正文
        if think:
            deltas.append(Delta(reasoning=think))
        if text:
            deltas.append(Delta(content=text))
    elif content_type == 10040:  # 思考块
        if not think:
            think = content.get("finish_title") or content.get("title") or content.get("text") or ""
        if think:
            deltas.append(Delta(reasoning=str(think)))
    # 2002 / 2 是推荐追问，忽略
    if not deltas:
        return "ignore", [], None
    return "delta", deltas, None


@register_adapter
class DoubaoWebAdapter(Adapter):
    """豆包网页版逆向适配器：浏览器 Cookie（sessionid）+ SSE 增量 + 深度思考开关。

    需要配置：``cookie``（浏览器 F12 复制的整段 Cookie，必须含 sessionid）；
    可选：``ms_token``（不填自动从 Cookie 取 msToken）、``base_url``、``models``、
    ``timeout``、``max_prompt_chars``、``test_prompt``（填了才做联网探活）。
    不支持 function calling —— 带 tools 的请求由网关做提示词模拟。
    """

    type_name = "doubao-web"
    description = "豆包网页版（www.doubao.com）逆向：Cookie（sessionid）+ SSE 增量，支持深度思考"
    config_template = {
        "cookie": "浏览器登录 www.doubao.com 后 F12 → Network → 任意请求 Request Headers 里复制整段 Cookie（必须含 sessionid）",
        "ms_token": "可选：Cookie 里的 msToken（留空自动从 Cookie 提取；伪造 msToken 反而会被限流）",
        "base_url": DEFAULT_BASE_URL,
        "models": list(DEFAULT_MODEL_PRESETS),
        "timeout": 300,
        "max_prompt_chars": DEFAULT_PROMPT_CHARS,
        "test_prompt": "",
    }

    @classmethod
    def emulated_function_call(cls) -> bool:
        return True

    @classmethod
    def function_call_supported(cls) -> bool:
        return False

    @classmethod
    def multi_round_supported(cls) -> bool:
        return True

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self._device_id = str(config.get("device_id") or f"7{self._rand_digits(18)}")
        self._web_id = str(config.get("web_id") or f"7{self._rand_digits(18)}")
        self._fp = str(config.get("fp") or f"verify_{self._rand_hex(8)}_{self._rand_token(32)}")
        self._cookies = parse_cookie(str(config.get("cookie") or ""))
        if not self._cookies.get("sessionid") and config.get("sessionid"):
            self._cookies["sessionid"] = str(config["sessionid"]).strip()

    # ---- 小工具 ----
    @staticmethod
    def _rand_digits(n: int) -> str:
        return "".join(str(int(c, 16) % 10) for c in uuid.uuid4().hex + uuid.uuid4().hex)[:n]

    @staticmethod
    def _rand_hex(n: int) -> str:
        return uuid.uuid4().hex[:n]

    @staticmethod
    def _rand_token(n: int) -> str:
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        raw = (uuid.uuid4().hex * 4)[:n]
        return "".join(alphabet[int(c, 16) % len(alphabet)] for c in raw)

    def _base_url(self) -> str:
        return str(self.config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    def supported_models(self) -> list[str]:
        models = self.config.get("models")
        if isinstance(models, list) and models:
            return [str(m) for m in models]
        return list(DEFAULT_MODEL_PRESETS.keys())

    def _cookie_header(self) -> str:
        if self.config.get("cookie"):
            return str(self.config["cookie"]).strip()
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def _ms_token(self) -> str:
        return str(self.config.get("ms_token") or self._cookies.get("msToken") or "").strip()

    def _csrf_token(self) -> str:
        return str(
            self._cookies.get("passport_csrf_token")
            or self._cookies.get("passport_csrf_token_default")
            or ""
        ).strip()

    def _resolve_deep_think(self, model: str, extra: dict[str, Any]) -> bool:
        if isinstance(extra.get("deep_think"), bool):
            return bool(extra["deep_think"])
        if isinstance(extra.get("thinking"), bool):
            return bool(extra["thinking"])
        if model in DEFAULT_MODEL_PRESETS:
            return bool(DEFAULT_MODEL_PRESETS[model].get("deep_think"))
        low = (model or "").lower()
        return any(k in low for k in ("think", "pro", "reason"))

    def _params(self) -> dict[str, str]:
        params = {
            "aid": "497858",
            "real_aid": "497858",
            "device_id": self._device_id,
            "tea_uuid": self._device_id,
            "web_id": self._web_id,
            "device_platform": "web",
            "language": "zh",
            "region": "CN",
            "sys_region": "CN",
            "pkg_type": "release_version",
            "version_code": str(self.config.get("version_code") or DEFAULT_VERSION_CODE),
            "pc_version": str(self.config.get("pc_version") or DEFAULT_PC_VERSION),
            "chromium_version": str(self.config.get("chromium_version") or DEFAULT_CHROMIUM_VERSION),
            "client_platform": "pc_client",
            "runtime": "web",
            "runtime_version": "3.5.4",
            "samantha_web": "1",
            "use-olympus-account": "1",
            "fp": self._fp,
            "web_tab_id": str(uuid.uuid4()),
        }
        ms_token = self._ms_token()
        if ms_token:
            params["msToken"] = ms_token
        return params

    def _headers(self, *, stream: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "text/event-stream" if stream else "application/json",
            "Content-Type": "application/json",
            "Origin": "https://www.doubao.com",
            "Referer": "https://www.doubao.com/chat/",
            "User-Agent": str(self.config.get("user_agent") or DEFAULT_UA),
            "Agw-Js-Conv": "str",
            "Cookie": self._cookie_header(),
        }
        csrf = self._csrf_token()
        if csrf:
            headers["x-tt-passport-csrf-token"] = csrf
        return headers

    def _build_payload(self, prompt: str, *, deep_think: bool) -> dict[str, Any]:
        return {
            "messages": [
                {
                    "content": json.dumps({"text": prompt}, ensure_ascii=False),
                    "content_type": 2001,
                    "attachments": [],
                    "references": [],
                }
            ],
            "completion_option": {
                "is_regen": False,
                "with_suggest": True,
                "need_create_conversation": True,
                "launch_stage": 1,
                "is_replace": False,
                "is_delete": False,
                "is_ai_playground": False,
                "memory_type": 2,
                "message_from": 0,
                "use_deep_think": bool(deep_think),
                "use_auto_cot": False,
                "resend_for_regen": False,
                "enable_commerce_credit": False,
            },
            "evaluate_option": {"web_ab_params": ""},
            "local_conversation_id": str(uuid.uuid4()),
            "local_message_id": str(uuid.uuid4()),
        }

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=float(self.config.get("timeout", 300)),
            transport=self.config.get("_transport"),  # 仅测试注入 httpx.MockTransport
        )

    def _require_cookie(self) -> None:
        if "sessionid=" not in self._cookie_header():
            raise AdapterError(
                "doubao-web 未配置登录 Cookie（至少需要 sessionid）：请到控制台「我的豆包」粘贴豆包网页版 Cookie"
            )

    # ---- 心跳 ----
    async def test(self) -> tuple[bool, str]:
        cookie = self._cookie_header()
        if not cookie or "sessionid=" not in cookie:
            return False, "未配置 Cookie：需要包含 sessionid 的豆包网页版 Cookie（控制台「我的豆包」粘贴）"
        prompt = str(self.config.get("test_prompt") or "").strip()
        if not prompt:
            # 不在账号里发消息：只做 Cookie 格式体检（看门狗每 30 分钟巡检，避免污染对话列表）
            return True, "ok"
        try:
            async with self._client() as client:
                url = f"{self._base_url()}{COMPLETION_PATH}"
                async with client.stream(
                    "POST",
                    url,
                    params=self._params(),
                    json=self._build_payload(prompt, deep_think=False),
                    headers=self._headers(stream=True),
                ) as resp:
                    if resp.status_code >= 400:
                        raw = (await resp.aread()).decode("utf-8", "replace")
                        return False, f"HTTP {resp.status_code}: {raw[:200]}"
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in ctype:
                        raw = (await resp.aread()).decode("utf-8", "replace")
                        return False, f"非 SSE 响应: {raw[:200]}"
                    async for line in resp.aiter_lines():
                        if line.startswith("data:"):
                            return True, "ok"
            return False, "上游没有返回任何 SSE 事件"
        except Exception as e:  # noqa: BLE001
            return False, f"{e.__class__.__name__}: {e}"

    # ---- 对话 ----
    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        self._require_cookie()
        prompt = flatten_messages(req.messages or [])
        if not prompt.strip():
            raise AdapterError("doubao-web：请求里没有可用文本内容")
        limit = int(self.config.get("max_prompt_chars") or DEFAULT_PROMPT_CHARS)
        if limit > 0 and len(prompt) > limit:
            # 网页端输入有长度上限：留尾部（当前问题与最近上下文）
            prompt = prompt[-limit:]
        deep_think = self._resolve_deep_think(req.model, req.extra or {})

        if os.environ.get("REVGATE_DEBUG_CAPTURE"):
            try:
                from pathlib import Path

                d = Path("/app/data/debug_req")
                d.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S")
                (d / f"{ts}_doubao_prompt.txt").write_text(prompt, encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass

        url = f"{self._base_url()}{COMPLETION_PATH}"
        emitted = False
        async with self._client() as client:
            async with client.stream(
                "POST",
                url,
                params=self._params(),
                json=self._build_payload(prompt, deep_think=deep_think),
                headers=self._headers(stream=True),
            ) as resp:
                if resp.status_code >= 400:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    if resp.status_code in (401, 403):
                        raise AdapterError(f"{LOGIN_EXPIRED_HINT}（HTTP {resp.status_code}）")
                    raise AdapterError(f"doubao-web completion: HTTP {resp.status_code} {raw[:300]}")

                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    raise self._error_from_body(raw)

                event_name: str | None = None
                data_lines: list[str] = []
                async for line in resp.aiter_lines():
                    if line == "":
                        if data_lines:
                            for d in self._handle_block("\n".join(data_lines), event_name):
                                emitted = True
                                yield d
                        data_lines = []
                        event_name = None
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:  # 流结束时最后一块没带空行
                    for d in self._handle_block("\n".join(data_lines), event_name):
                        emitted = True
                        yield d

        if not emitted:
            raise AdapterError(
                "doubao-web 上游返回空响应：Cookie 可能已失效或触发风控，"
                "请到控制台「我的豆包」重新粘贴 Cookie 后再试"
            )
        yield Delta(finish_reason="stop")

    def _error_from_body(self, raw: str) -> AdapterError:
        """非 SSE 响应（常见为 JSON 错误）：翻译成可操作的中文提示。"""
        text = (raw or "").strip()
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        if isinstance(body, dict):
            code = str(body.get("code") or "")
            msg = str(body.get("msg") or body.get("message") or "")
            full = f"{msg} {code}".strip()
            if "710022004" in full:
                return AdapterError(_RISK_HINT)
            if code == "710012001" or is_auth_error(full):
                return AdapterError(f"{LOGIN_EXPIRED_HINT}（上游：{msg or code}）")
            return AdapterError(f"doubao-web 上游错误: {text[:300]}")
        return AdapterError(f"doubao-web completion: 非 SSE 响应: {text[:200]}")

    def _handle_block(self, raw: str, event_name: str | None) -> list[Delta]:
        text = (raw or "").strip()
        if not text or text == "[DONE]":
            return []
        try:
            data = json.loads(text)
        except ValueError:
            return []
        if not isinstance(data, dict):
            return []
        if event_name == "gateway-error":
            err_msg = str(data.get("message") or data.get("msg") or text)[:300]
            raise AdapterError(f"{LOGIN_EXPIRED_HINT}（gateway-error: {err_msg}）")
        kind, deltas, err = parse_event(data)
        if err:
            if "710022004" in err:
                raise AdapterError(_RISK_HINT)
            if is_auth_error(err):
                raise AdapterError(f"{LOGIN_EXPIRED_HINT}（上游：{err}）")
            raise AdapterError(err)
        return deltas
