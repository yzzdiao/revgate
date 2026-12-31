"""腾讯 WorkBuddy 渠道适配器。

WorkBuddy（workbuddy.cn）直连 ``/v2/chat/completions``：OpenAI 兼容的 SSE 流式协议，
**原生支持 function/tool calling**，还带 ``reasoning_content`` 思考流，模型池包含
DeepSeek / GLM / Kimi / MiniMax / 混元等（由账号的订阅决定可用范围）。

鉴权两种：
- OAuth 插件登录令牌：``access_token``（Bearer）+ ``refresh_token``，由服务端
  ``WorkBuddyTokenRefresher`` 在 401 时自动续期（控制台「我的 WorkBuddy」一键登录）；
- API Key（``ck_`` 开头，个人账号需要付费订阅才能创建长期 Key）：``X-API-Key`` + Bearer + ``X-User-Id: anonymous_<末8位>``。

协议细节参考 workbuddy-cli（npm: workbuddy-cli）的 wire 实现：
- 首条消息必须是 system（没有就补一句）；
- 请求头带会话追踪 ID：X-Conversation-ID / X-Conversation-Request-ID /
  X-Conversation-Message-ID / X-Request-ID，值用前两条 user 消息做稳定哈希，
  使多轮工具调用落在同一个会话里；
- 流内会有 ``: heartbeat`` 注释行与空 delta 块，需要忽略；usage 在最后一个 chunk。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from revgate_core.adapter import Adapter, AdapterError, ChatRequest, Delta, register_adapter

DEFAULT_BASE_URL = "https://www.workbuddy.cn"
CLIENT_APP_VERSION = "5.9.3"
CLIENT_CLI_VERSION = "2.165.0"
DEFAULT_DOMAIN = "www.workbuddy.cn"

# 账号实测可用的常用模型（绑定时会再拉 /v3/config 覆盖成账号真实可用列表）
DEFAULT_MODELS = [
    "auto",
    "deepseek-v4.1-flash",
    "deepseek-v4-pro",
    "glm-5.4",
    "glm-5.3",
    "kimi-k3.1-pro",
    "kimi-k2.5",
    "minimax-m4",
    "qwen4-max",
    "hy4std",
    "hunyuan-2.0-thinking",
    "fast-model",
    "balanced-model",
    "deep-model",
]

_SNIPPED_EXTRA_KEYS = ("stream_options", "store", "metadata", "service_tier")


def client_user_agent() -> str:
    return f"WorkBuddy/{CLIENT_APP_VERSION} WorkBuddy/{CLIENT_APP_VERSION} CLI/{CLIENT_CLI_VERSION}"


def extract_model_ids(config_json: Any) -> list[str]:
    """从 /v3/config 的返回里提取可用模型 id（过滤图片/视频类模型）。"""
    out: list[str] = []

    def add(m: Any) -> None:
        if not isinstance(m, dict):
            return
        mid = str(m.get("id") or m.get("model") or "").strip()
        if not mid or mid in out:
            return
        tags = [str(t).lower() for t in (m.get("tags") or [])]
        if any(("image" in t or "video" in t) for t in tags):
            return
        out.append(mid)

    if not isinstance(config_json, dict):
        return out
    data = config_json.get("data") if isinstance(config_json.get("data"), dict) else config_json
    if isinstance(data, dict):
        for m in data.get("models") or []:
            add(m)
        agents = data.get("agents")
        if isinstance(agents, dict):
            iterable = list(agents.values())
        elif isinstance(agents, list):
            iterable = agents
        else:
            iterable = []
        for agent in iterable:
            if isinstance(agent, dict):
                for m in agent.get("models") or []:
                    add(m)
    return out


def _text_of(message: dict[str, Any] | None) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in (None, "text", "input_text"):
                parts.append(str(p.get("text") or ""))
        return "".join(parts)
    return ""


def _sha256_32(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


@register_adapter
class WorkBuddyAdapter(Adapter):
    """腾讯 WorkBuddy（workbuddy.cn）OpenAI 兼容网关渠道：原生工具调用 + 思考流。"""

    type_name = "workbuddy"
    description = "腾讯 WorkBuddy（workbuddy.cn）渠道：原生 tools / 思考流，支持 OAuth 自动续期与 API Key"
    config_template = {
        "base_url": DEFAULT_BASE_URL,
        "auth_source": "oauth",
        "access_token": "（控制台「我的 WorkBuddy」登录后自动写入）",
        "refresh_token": "",
        "user_id": "",
        "enterprise_id": "",
        "domain": DEFAULT_DOMAIN,
        "models": DEFAULT_MODELS,
        "timeout": 600,
    }

    # ---------- 配置解析 ----------
    def _base_url(self) -> str:
        return str(self.config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    def _domain(self) -> str:
        return str(self.config.get("domain") or DEFAULT_DOMAIN)

    def _auth_source(self) -> str:
        src = str(self.config.get("auth_source") or "").strip().lower()
        if src in ("oauth", "api-key"):
            return src
        if self.config.get("refresh_token"):
            return "oauth"
        token = str(self.config.get("api_key") or self.config.get("access_token") or "")
        if self.config.get("api_key") or token.startswith("ck_"):
            return "api-key"
        return "oauth"

    def _token(self) -> str:
        if self._auth_source() == "api-key":
            return str(self.config.get("api_key") or self.config.get("access_token") or "").strip()
        return str(self.config.get("access_token") or "").strip()

    def _base_headers(self, *, accept: str = "application/json") -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": client_user_agent(),
            "X-Domain": self._domain(),
            "X-Product": "SaaS",
            "X-IDE-Type": "WorkBuddy",
            "X-IDE-Name": "WorkBuddy",
            "X-IDE-Version": CLIENT_APP_VERSION,
            "X-Requested-With": "XMLHttpRequest",
            "X-Agent-Intent": "craft",
            "X-Agent-Purpose": "conversation",
            "X-Agent-Type": "main",
            "X-Agent-Runtime": "local-agent",
        }
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if self._auth_source() == "api-key":
            if token:
                headers["X-API-Key"] = token
                headers["X-User-Id"] = "anonymous_" + token[-8:]
        else:
            uid = str(self.config.get("user_id") or "").strip()
            if uid:
                headers["X-User-Id"] = uid
            ent = str(self.config.get("enterprise_id") or "").strip()
            if ent:
                headers["X-Enterprise-Id"] = ent
                headers["X-Tenant-Id"] = ent
        return headers

    def _conversation_headers(self, req: ChatRequest) -> dict[str, str]:
        messages = req.messages or []
        first_user = next((m for m in messages if isinstance(m, dict) and m.get("role") == "user"), None)
        last_user = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"), None)
        conv_id = _sha256_32("wb-conv:" + _text_of(first_user))
        turn_id = _sha256_32("wb-turn:" + conv_id + "|" + _text_of(last_user) + "|" + str(len(messages)))
        msg_id = uuid.uuid4().hex
        return {
            "X-Conversation-ID": conv_id,
            "X-Conversation-Request-ID": turn_id,
            "X-Conversation-Message-ID": msg_id,
            "X-Request-ID": msg_id,
        }

    def _client(self) -> httpx.AsyncClient:
        timeout = float(self.config.get("timeout", 600))
        # _transport 仅供测试注入 httpx.MockTransport，生产配置不会出现
        return httpx.AsyncClient(timeout=timeout, transport=self.config.get("_transport"))

    # ---------- 载荷构造 ----------
    def _build_payload(self, req: ChatRequest) -> dict[str, Any]:
        payload: dict[str, Any] = req.to_openai_payload()
        payload["stream"] = True
        for k in _SNIPPED_EXTRA_KEYS:
            payload.pop(k, None)

        # 官方 CLI 用 max_tokens；新客户端发来的 max_completion_tokens 改写成 max_tokens
        mct = payload.get("max_completion_tokens")
        if mct is not None and not payload.get("max_tokens"):
            payload["max_tokens"] = mct
        payload.pop("max_completion_tokens", None)

        # 工具：空列表去掉；tool_choice=none 表示本次不给工具
        tools = payload.get("tools")
        if isinstance(tools, list) and not tools:
            payload.pop("tools", None)
            payload.pop("tool_choice", None)
        elif payload.get("tool_choice") == "none":
            payload.pop("tools", None)
            payload.pop("tool_choice", None)

        # 角色规范化：developer → system；首条必须是 system
        raw_messages = payload.get("messages") or []
        messages: list[dict[str, Any]] = []
        for m in raw_messages:
            if not isinstance(m, dict):
                continue
            item = dict(m)
            if item.get("role") == "developer":
                item["role"] = "system"
            messages.append(item)
        if not messages or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": "You are a helpful assistant."})
        payload["messages"] = messages
        return payload

    # ---------- 错误翻译 ----------
    @staticmethod
    def _format_http_error(status: int, body: str) -> str:
        msg = ""
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
            elif err:
                msg = str(err)
            if not msg:
                msg = str(data.get("msg") or data.get("message") or data.get("detail") or "")
        if not msg:
            msg = body
        msg = (msg or "").strip()[:300]
        if status == 401:
            return f"WorkBuddy 登录态已失效（invalid_token）: {msg or 'unauthorized'}，请到控制台「我的 WorkBuddy」重新登录"
        if status == 429:
            return f"WorkBuddy 限流或额度不足（HTTP 429）: {msg}"
        if status == 403:
            low = msg.lower()
            if "subscription" in low or "membership" in low or "订阅" in msg or "会员" in msg:
                return f"WorkBuddy 账号无此权限（可能需要付费订阅）: {msg}"
            return f"WorkBuddy 拒绝访问（HTTP 403）: {msg}"
        return f"WorkBuddy HTTP {status}: {msg or body[:300]}"

    @staticmethod
    def _biz_error_text(data: dict[str, Any]) -> str:
        code = data.get("code")
        msg = str(data.get("msg") or data.get("message") or "未知错误")
        return f"code={code} {msg}"

    # ---------- 心跳检测 ----------
    async def test(self) -> tuple[bool, str]:
        try:
            headers = self._base_headers(accept="application/json")
            async with self._client() as client:
                r = await client.get(f"{self._base_url()}/v3/config", headers=headers)
            if r.status_code >= 400:
                return False, self._format_http_error(r.status_code, r.text)
            try:
                data = r.json()
            except ValueError:
                return True, "ok"
            if isinstance(data, dict) and data.get("code") not in (None, 0):
                return False, self._biz_error_text(data)
            return True, "ok"
        except Exception as e:  # noqa: BLE001
            return False, f"{e.__class__.__name__}: {e}"

    # ---------- 聊天 ----------
    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        payload = self._build_payload(req)
        url = f"{self._base_url()}/v2/chat/completions"
        headers = self._base_headers(accept="text/event-stream")
        headers.update(self._conversation_headers(req))

        async with self._client() as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    raise AdapterError(self._format_http_error(resp.status_code, body))

                ctype = resp.headers.get("content-type", "")
                if "text/event-stream" not in ctype:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    try:
                        data = json.loads(raw)
                    except ValueError as e:
                        raise AdapterError(f"WorkBuddy 返回非 JSON 内容: {raw[:300]}") from e
                    if isinstance(data, dict) and data.get("code") not in (None, 0) and not data.get("choices"):
                        raise AdapterError(f"WorkBuddy 返回错误: {self._biz_error_text(data)}")
                    yield self._delta_from_non_stream(data)
                    return

                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue  # 含 ": heartbeat" 注释行
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        obj = json.loads(data_str)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("error"):
                        err = obj["error"]
                        if isinstance(err, dict):
                            raise AdapterError(f"WorkBuddy 流内错误: {err.get('message') or err}")
                        raise AdapterError(f"WorkBuddy 流内错误: {err}")
                    if obj.get("code") not in (None, 0) and not obj.get("choices"):
                        raise AdapterError(f"WorkBuddy 返回错误: {self._biz_error_text(obj)}")
                    for d in self._deltas_from_chunk(obj):
                        yield d

    @staticmethod
    def _delta_from_non_stream(obj: dict[str, Any]) -> Delta:
        choice = (obj.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = None
        if msg.get("tool_calls"):
            # 非流式回包里的 tool_calls 转成带 index 的片段形态，方便上层统一走合并逻辑
            tool_calls = [
                {
                    "index": i,
                    "id": tc.get("id", ""),
                    "type": tc.get("type", "function"),
                    "function": tc.get("function") or {},
                }
                for i, tc in enumerate(msg["tool_calls"])
            ]
        return Delta(
            content=msg.get("content"),
            reasoning=msg.get("reasoning_content"),
            tool_calls=tool_calls,
            finish_reason=choice.get("finish_reason", "stop"),
            usage=obj.get("usage"),
            model=obj.get("model"),
        )

    @staticmethod
    def _deltas_from_chunk(obj: dict[str, Any]) -> list[Delta]:
        out: list[Delta] = []
        for choice in obj.get("choices") or []:
            delta = choice.get("delta") or {}
            tool_calls = delta.get("tool_calls") or None
            # WorkBuddy 每个 chunk 都带 "tool_calls": [] / 空串字段，空值不算有效负载
            content = delta.get("content") or None
            reasoning = delta.get("reasoning_content") or None
            finish = choice.get("finish_reason") or None
            if content or reasoning or tool_calls or finish:
                out.append(
                    Delta(
                        content=content,
                        reasoning=reasoning,
                        tool_calls=tool_calls,
                        finish_reason=finish,
                        model=obj.get("model"),
                    )
                )
        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            out.append(Delta(usage=usage, model=obj.get("model")))
        return out
