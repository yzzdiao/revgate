"""网页会话型逆向适配器「模板」。

这是一个可运行但故意保持通用的骨架：它假设目标站点提供一个
「POST 对话接口 + SSE 流式返回（或整包 JSON）」的私有 API，用 Cookie/Token 鉴权。
拿到某个站点的抓包结果后，复制本文件改名为 <站点>.py，改这几处即可：

  1. config_template：按抓包填 base_url / path / 鉴权头 / 模型名
  2. _build_payload()：按抓包改请求体字段名（很多站点叫 conversation_id / parent_id 等）
  3. _extract_text() / _extract_finish()：按抓包改响应字段路径
  4. test()：换成一个轻量探测请求（比如拉会话列表或 /me），不要用聊天接口做心跳，费额度
  5. 在 config.yaml 的 plugins 里加上它的模块路径（例如 "my_adapters.my_site"）

如果目标站点是「一个对话一个 chat_session_id + 每轮带 parent_message_id」的有状态网页会话，
不要自己每轮新建对话：复用 revgate_adapters.session.ConversationStore（plan_turn / commit）来判定
能否沿用旧远端会话，完整写法参考同目录的 deepseek_web.py 与 docs/adapter-guide.md「会话型适配器」一节。
（适配器实例会随渠道缓存长期存活，所以会话记录挂在适配器 self 上是有效的。）

也可以直接放在 revgate-adapters 包里，但建议单独建包，避免和上游同步时冲突。
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from revgate_core.adapter import Adapter, AdapterError, ChatRequest, Delta, register_adapter


@register_adapter
class WebSessionAdapter(Adapter):
    type_name = "web-session"
    description = "网页会话型逆向适配器模板：Cookie/Token + SSE 私有接口，复制本文件改造成具体站点"
    config_template = {
        "base_url": "https://example.com",
        "path": "/api/chat/completions",
        "token": "抓包拿到的 Cookie / Bearer Token",
        "models": ["web-model"],
        "headers": {},
        "timeout": 180,
    }

    @classmethod
    def function_call_supported(cls) -> bool:
        return False  # 模板只透传文本；站点支持 tools 时在子类里覆写为 True

    def _url(self) -> str:
        base = str(self.config.get("base_url", "")).rstrip("/")
        path = str(self.config.get("path", ""))
        return f"{base}/{path.lstrip('/')}" if path else base

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": str(self.config.get("user_agent", "Mozilla/5.0")),
        }
        token = self.config.get("token")
        if token:
            # 大多数站点用 Bearer；若是 Cookie 鉴权，改成 "Cookie": token
            headers["Authorization"] = f"Bearer {token}"
        extra = self.config.get("headers") or {}
        if isinstance(extra, dict):
            headers.update({str(k): str(v) for k, v in extra.items()})
        return headers

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=float(self.config.get("timeout", 180)),
            transport=self.config.get("_transport"),  # 测试注入用
        )

    # ---- 可按站点改造的钩子 ----
    def _build_payload(self, req: ChatRequest) -> dict[str, Any]:
        return {
            "model": req.model,
            "messages": req.messages,
            "stream": True,
            **({"temperature": req.temperature} if req.temperature is not None else {}),
        }

    def _extract_delta(self, obj: dict[str, Any]) -> Delta:
        """从一行 SSE JSON 里取增量。默认按 OpenAI 风格；站点不同就改这里。"""
        choices = obj.get("choices") or []
        if choices:
            c0 = choices[0]
            delta = c0.get("delta") or c0.get("message") or {}
            return Delta(
                content=delta.get("content"),
                reasoning=delta.get("reasoning_content"),
                tool_calls=delta.get("tool_calls"),
                finish_reason=c0.get("finish_reason"),
                usage=obj.get("usage"),
                model=obj.get("model"),
            )
        # 兜底：有的站点直接返回 {"text": "..."} / {"content": "..."}
        text = obj.get("text") or obj.get("content") or obj.get("delta")
        if isinstance(text, str):
            return Delta(content=text)
        return Delta()

    # ---- 协议实现 ----
    async def test(self) -> tuple[bool, str]:
        try:
            async with self._client() as client:
                r = await client.get(str(self.config.get("base_url", "")), headers=self._headers())
            # 模板只判断「站点是否可达」；真实站点请换成拉用户信息之类的轻量接口
            return (r.status_code < 500), f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            return False, f"{e.__class__.__name__}: {e}"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        payload = self._build_payload(req)
        async with self._client() as client:
            async with client.stream(
                "POST", self._url(), json=payload, headers=self._headers()
            ) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    raise AdapterError(f"HTTP {resp.status_code}: {body[:300]}")

                ctype = resp.headers.get("content-type", "")
                if "text/event-stream" not in ctype:
                    obj = json.loads((await resp.aread()).decode("utf-8", "replace"))
                    yield self._extract_delta(obj)
                    return

                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        obj = json.loads(data_str)
                    except ValueError:
                        continue
                    if err := obj.get("error"):
                        raise AdapterError(str(err))
                    d = self._extract_delta(obj)
                    if d.content is not None or d.reasoning is not None or d.tool_calls or d.finish_reason or d.usage:
                        yield d