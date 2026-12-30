from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient

from revgate_core import Adapter, AdapterError, AppConfig, ChatRequest, DatabaseConfig, Delta, register_adapter


@register_adapter
class MockFailAdapter(Adapter):
    """仅测试用：永远失败的适配器，用于验证失败切换与心跳摘除。"""

    type_name = "mock-fail"
    description = "永远失败（仅测试）"
    config_template = {"models": ["mock-fail"]}

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["mock-fail"])

    async def test(self) -> tuple[bool, str]:
        return False, "mock failure"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        if False:  # pragma: no cover —— 让它成为异步生成器
            yield Delta()
        raise AdapterError("mock fail")


@register_adapter
class MockSlowAdapter(Adapter):
    """仅测试用：等一会儿再回显，用于验证渠道并发上限。"""

    type_name = "mock-slow"
    description = "慢速回显（仅测试）"
    config_template = {"models": ["slow-model"], "delay": 0.25}

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["slow-model"])

    async def test(self) -> tuple[bool, str]:
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        await asyncio.sleep(float(self.config.get("delay", 0.25)))
        last = ""
        for m in reversed(req.messages):
            if m.get("role") == "user":
                last = str(m.get("content", ""))
                break
        yield Delta(content="slow: " + last)
        yield Delta(finish_reason="stop", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})


@register_adapter
class MockHangAdapter(Adapter):
    """仅测试用：迟迟不吐第一个 token，用于验证首 token 超时切换。"""

    type_name = "mock-hang"
    description = "卡住不回显（仅测试）"
    config_template = {"models": ["hang-model"], "delay": 5}

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["hang-model"])

    async def test(self) -> tuple[bool, str]:
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        await asyncio.sleep(float(self.config.get("delay", 5)))
        yield Delta(content="too late")
        yield Delta(finish_reason="stop")


@register_adapter
class MockToolsAdapter(Adapter):
    """仅测试用：模拟 DeepSeek 式「思考 + 工具调用」，并记录最近一次收到的内部请求。"""

    type_name = "mock-tools"
    description = "思考 + 工具调用（仅测试）"
    config_template = {"models": ["tool-model"]}
    last_request: ChatRequest | None = None

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["tool-model"])

    async def test(self) -> tuple[bool, str]:
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        type(self).last_request = req
        last_text = ""
        for m in reversed(req.messages):
            if m.get("role") == "user":
                last_text = str(m.get("content") or "")
                break
        yield Delta(reasoning="先思考一下")
        if "call_tool" in last_text:
            # 流式工具调用片段：第一片带 id/name，后续片只带 arguments
            yield Delta(tool_calls=[{
                "index": 0, "id": "call_abc123", "type": "function",
                "function": {"name": "get_weather", "arguments": ""},
            }])
            yield Delta(tool_calls=[{"index": 0, "function": {"arguments": '{"city":'}}])
            yield Delta(tool_calls=[{"index": 0, "function": {"arguments": '"南京"}'}}])
            yield Delta(finish_reason="tool_calls", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        else:
            yield Delta(content="done: " + last_text)
            yield Delta(finish_reason="stop", usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7})


@register_adapter
class MockEmuAdapter(Adapter):
    """仅测试用：没有 tools 协议、但支持提示词模拟的上游（类似 DeepSeek 网页版）。"""

    type_name = "mock-emu"
    description = "无 tools 协议 + 提示词模拟（仅测试）"
    config_template = {"models": ["emu-model"], "reply": ""}
    last_request: ChatRequest | None = None

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["emu-model"])

    @classmethod
    def function_call_supported(cls) -> bool:
        return False

    @classmethod
    def emulated_function_call(cls) -> bool:
        return True

    async def test(self) -> tuple[bool, str]:
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        type(self).last_request = req
        reply = str(self.config.get("reply") or "")
        if not reply:
            reply = '<tool_call>{"name": "get_weather", "arguments": {"city": "南京"}}</tool_call>'
        for ch in reply:
            yield Delta(content=ch)
        yield Delta(finish_reason="stop", usage={"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10})


@register_adapter
class MockExpireAdapter(Adapter):
    """仅测试用：模拟「userToken 过期 → 续期后换新 token 才能用」的渠道。"""

    type_name = "mock-expire"
    description = "userToken 过期模拟（仅测试）"
    config_template = {"models": ["exp-model"]}
    chat_calls: int = 0

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or ["exp-model"])

    async def test(self) -> tuple[bool, str]:
        if self.config.get("token") != "fresh":
            return False, "deepseek-web 渠道账号已在 DeepSeek 侧登出（userToken 失效）"
        return True, "ok"

    async def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        type(self).chat_calls += 1
        if self.config.get("token") != "fresh":
            raise AdapterError("deepseek-web 渠道账号已在 DeepSeek 侧登出（userToken 失效）：请重新扫码登录")
        yield Delta(content="hello after refresh")
        yield Delta(finish_reason="stop", usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3})


ADMIN_TOKEN = "test-admin-token"


@pytest.fixture
def config(tmp_path):
    return AppConfig(
        admin={"token": ADMIN_TOKEN},
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'revgate_test.db'}"),
        watchdog={"enabled": False, "interval": 3600, "timeout": 5, "fail_limit": 2},
    )


@pytest.fixture
def app(config):
    from revgate_server import create_app

    return create_app(config, start_watchdog=False)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def admin_headers():
    return {"X-Admin-Token": ADMIN_TOKEN}


@pytest.fixture
def make_channel(client, admin_headers):
    def _make(name: str, type_: str = "mock-echo", models=None, priority: int = 10, config: dict | None = None):
        body = {"name": name, "type": type_, "priority": priority}
        if models is not None:
            body["models"] = models
        if config is not None:
            body["config"] = config
        r = client.post("/admin/api/channels", json=body, headers=admin_headers)
        assert r.status_code == 200, r.text
        return r.json()

    return _make


@pytest.fixture
def make_key(client, admin_headers):
    def _make(name: str = "test-key"):
        r = client.post("/admin/api/keys", json={"name": name}, headers=admin_headers)
        assert r.status_code == 200, r.text
        return r.json()["key"]

    return _make