"""本地回显适配器：不访问任何外部服务，用于联调、压测与管理台演示。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from revgate_core.adapter import Adapter, ChatRequest, Delta, register_adapter


@register_adapter
class MockEchoAdapter(Adapter):
    type_name = "mock-echo"
    description = "本地回显适配器，不调用任何外部服务，用于联调与测试"
    config_template = {"models": ["mock-gpt"], "prefix": "echo: "}

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["mock-gpt"])

    @classmethod
    def function_call_supported(cls) -> bool:
        return False  # 只回显文本，不产出 tool_calls

    async def test(self) -> tuple[bool, str]:
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        prefix = str(self.config.get("prefix", "echo: "))
        last = ""
        for m in reversed(req.messages):
            if m.get("role") == "user":
                c = m.get("content")
                last = c if isinstance(c, str) else str(c)
                break
        text = prefix + last
        yield Delta(model=req.model)
        # 按小块吐，模拟流式
        for i in range(0, len(text), 4):
            await asyncio.sleep(0)
            yield Delta(content=text[i : i + 4])
        prompt_tokens = sum(len(str(m.get("content", ""))) for m in req.messages)
        completion_tokens = len(text)
        yield Delta(
            finish_reason="stop",
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        )