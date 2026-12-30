"""v0.5 测试：CORS、渠道编辑（配置变更复位健康状态）、管理台编辑入口、示例配置。"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from revgate_core import AppConfig, DatabaseConfig, load_config

ADMIN_TOKEN = "test-admin-token"


def test_cors_preflight_and_simple_request_allowed(client):
    # 预检：浏览器端聊天客户端（NextChat/Lobe 等）直连 /v1/* 时会先发 OPTIONS
    r = client.options(
        "/v1/chat/completions",
        headers={
            "Origin": "https://chat.example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "authorization" in r.headers.get("access-control-allow-headers", "").lower()

    # 实际请求也带 CORS 头（未带 Key 也是 401，但头要在）
    r2 = client.get("/v1/models", headers={"Origin": "https://chat.example.com"})
    assert r2.status_code == 401
    assert r2.headers.get("access-control-allow-origin") == "*"


def test_cors_can_be_disabled_by_config(tmp_path):
    from revgate_server import create_app

    cfg = AppConfig(
        admin={"token": ADMIN_TOKEN},
        database=DatabaseConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cors_off.db'}"),
        watchdog={"enabled": False},
        server={"cors_origins": []},
    )
    app = create_app(cfg, start_watchdog=False)
    with TestClient(app) as c:
        r = c.options(
            "/v1/chat/completions",
            headers={
                "Origin": "https://chat.example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert "access-control-allow-origin" not in r.headers


def test_patch_channel_config_resets_health(client, admin_headers, make_channel, make_key):
    # 用一个必然失败的适配器渠道，连续请求到被自动摘除（fixture 里 fail_limit=2）
    ch = make_channel("ch-fail", type_="mock-fail", models=["fail-m"])
    key = make_key()
    for _ in range(2):
        r = client.post(
            "/v1/chat/completions",
            json={"model": "fail-m", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {key}"},
        )
        assert r.status_code >= 500
    row = next(x for x in client.get("/admin/api/channels", headers=admin_headers).json()["items"] if x["id"] == ch["id"])
    assert row["healthy"] is False and row["fail_count"] >= 2 and row["last_error"]

    # 只改名字：不应复位健康状态
    r_name = client.patch(f"/admin/api/channels/{ch['id']}", json={"name": "ch-renamed"}, headers=admin_headers)
    assert r_name.status_code == 200
    assert r_name.json()["healthy"] is False

    # 改 config（例如换了新 user_token / 新 wasm 路径）：复位 healthy / fail_count / last_error
    r_cfg = client.patch(
        f"/admin/api/channels/{ch['id']}",
        json={
            "config": {"models": ["fail-m"], "fixed": True},
            "priority": 5,
            "models": ["fail-m", "alias-m"],
            "model_mapping": {"deepseek-chat": "fail-m"},
        },
        headers=admin_headers,
    )
    assert r_cfg.status_code == 200
    body = r_cfg.json()
    assert body["healthy"] is True
    assert body["fail_count"] == 0
    assert body["last_error"] is None
    assert body["config"] == {"models": ["fail-m"], "fixed": True}
    assert body["priority"] == 5
    assert body["models"] == ["fail-m", "alias-m"]
    assert body["model_mapping"] == {"deepseek-chat": "fail-m"}


def test_console_html_has_channel_edit_and_user_ui():
    html = (Path(__file__).resolve().parent.parent / "apps/revgate-server/src/revgate_server/static/console.html").read_text(encoding="utf-8")
    for marker in ("function editChannel(", "function cancelChannelEdit(", "保存修改", "取消编辑", "chCancelBtn", "我的 DeepSeek", "登录并绑定"):
        assert marker in html, marker


def test_example_config_has_cors_origins():
    cfg_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    cfg = load_config(cfg_path)
    assert cfg.server.cors_origins == ["*"]
    assert cfg.gateway.balance_strategy == "balanced"