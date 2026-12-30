"""OpenAI 兼容直通适配器：转发到任意 OpenAI 兼容上游（DeepSeek 官方 / one-api / 中转站 / 自建 vLLM 等）。

这是最稳妥、可长期依赖的「正规渠道」适配器；逆向类适配器可以照它的写法，把 httpx 请求换成对应站点的私有接口。
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from revgate_core.adapter import Adapter, AdapterError, ChatRequest, Delta, register_adapter


@register_adapter
class OpenAICompatAdapter(Adapter):
    type_name = "openai-compat"
    description = "转发到任意 OpenAI 兼容上游（DeepSeek 官方、one-api、中转站等）"
    config_template = {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "sk-xxx",
        "models": ["deepseek-chat"],
        "timeout": 120,
    }

    def _base_url(self) -> str:
        return str(self.config.get("base_url", "")).rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self.config.get("api_key") or self.config.get("token")
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _client(self) -> httpx.AsyncClient:
        timeout = float(self.config.get("timeout", 120))
        # _transport 仅供测试注入 httpx.MockTransport，生产配置不会出现
        return httpx.AsyncClient(timeout=timeout, transport=self.config.get("_transport"))

    def _build_payload(self, req: ChatRequest) -> dict[str, Any]:
        """请求体构造钩子：子类可覆盖做参数适配。默认原样透传（含 extra 里的 tools/thinking 等）。"""
        return req.to_openai_payload()

    async def test(self) -> tuple[bool, str]:
        try:
            async with self._client() as client:
                r = await client.get(f"{self._base_url()}/models", headers=self._headers())
            if r.status_code == 200:
                return True, "ok"
            return False, f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:  # noqa: BLE001
            return False, f"{e.__class__.__name__}: {e}"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        payload: dict[str, Any] = self._build_payload(req)
        payload["stream"] = True
        url = f"{self._base_url()}/chat/completions"

        async with self._client() as client:
            async with client.stream("POST", url, json=payload, headers=self._headers()) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    raise AdapterError(f"上游 HTTP {resp.status_code}: {body[:500]}")

                ctype = resp.headers.get("content-type", "")
                if "text/event-stream" not in ctype:
                    # 有些中转会忽略 stream=true 直接回完整 JSON，这里兜底兼容
                    data = json.loads((await resp.aread()).decode("utf-8", "replace"))
                    yield self._delta_from_non_stream(data)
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
                {"index": i, "id": tc.get("id", ""), "type": tc.get("type", "function"), "function": tc.get("function") or {}}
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
            d = Delta(
                content=delta.get("content"),
                reasoning=delta.get("reasoning_content"),
                tool_calls=delta.get("tool_calls"),
                finish_reason=choice.get("finish_reason"),
                model=obj.get("model"),
            )
            if d.has_payload() and (d.content is not None or d.reasoning is not None or d.tool_calls or d.finish_reason):
                out.append(d)
        if obj.get("usage"):
            out.append(Delta(usage=obj["usage"], model=obj.get("model")))
        return out