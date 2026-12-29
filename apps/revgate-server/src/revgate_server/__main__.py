"""启动入口：revgate-server [--config config.yaml] [--reload]"""
from __future__ import annotations

import argparse
import os

import uvicorn

from revgate_core import load_config

from .app import create_app


def get_app():
    """给 uvicorn --reload 用的工厂：从 REVGATE_CONFIG 环境变量读取配置路径。"""
    return create_app(load_config(os.environ.get("REVGATE_CONFIG")))


def main() -> None:
    parser = argparse.ArgumentParser(prog="revgate-server", description="RevGate LLM 网关")
    parser.add_argument(
        "--config",
        default=os.environ.get("REVGATE_CONFIG", "config.yaml"),
        help="配置文件路径（默认 ./config.yaml，不存在时用内置默认值）",
    )
    parser.add_argument("--no-watchdog", action="store_true", help="不启动心跳巡检（调试用）")
    parser.add_argument("--reload", action="store_true", help="开发模式：改代码自动重载")
    args = parser.parse_args()

    cfg = load_config(args.config)
    os.environ["REVGATE_CONFIG"] = args.config

    if args.reload:
        uvicorn.run(
            "revgate_server.__main__:get_app",
            factory=True,
            host=cfg.server.host,
            port=cfg.server.port,
            reload=True,
            log_level="info",
        )
        return

    app = create_app(cfg, start_watchdog=not args.no_watchdog)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level="info")


if __name__ == "__main__":
    main()