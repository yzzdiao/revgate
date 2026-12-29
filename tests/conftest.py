from __future__ import annotations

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