"""应用配置：config.yaml + 环境变量覆盖。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    # 生产环境放在反代后面时保持 127.0.0.1，由 Nginx/Caddy 转发
    port: int = 3000
    # 允许跨域访问 /v1/* 与 /admin/api/* 的来源；["*"] = 任意来源（鉴权靠 Bearer Key / X-Admin-Token）
    # 浏览器端聊天客户端（NextChat/Lobe 等直接在前端调 API）需要它；只给自己脚本用可改为 ["https://your.app"] 或 []
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])


class AdminConfig(BaseModel):
    # 管理台密码 / 管理 API 的 X-Admin-Token，生产环境务必改掉默认值
    token: str = "12345678"


class DatabaseConfig(BaseModel):
    url: str = "sqlite+aiosqlite:///./data/revgate.db"


class WatchdogConfig(BaseModel):
    enabled: bool = True
    interval: int = 1800  # 巡检周期（秒）
    timeout: int = 300    # 单渠道单次 test() 超时（秒）
    fail_limit: int = 3   # 连续失败几次后自动摘除该渠道


class LoggingConfig(BaseModel):
    level: str = "INFO"


class GatewayConfig(BaseModel):
    # 首 token 超时（秒）：适配器超过该时间还没有吐出第一个 Delta 就判定失败并切换候选渠道；0 表示不限制
    first_token_timeout: float = 30.0
    # 同优先级内的渠道选择策略：
    #   balanced（默认）—— 最近使用时间 + 在途请求数惩罚（last_used + 5s×inflight 最小者优先），适合网页会话型渠道，自然错峰轮转
    #   priority —— 平滑加权轮询（smooth WRR），按渠道 weight 分配流量，适合官方 API 多 Key 池
    # 两种策略都先按 priority 分层（数字小优先），priority 不同的渠道不会混在一起调度
    balance_strategy: Literal["balanced", "priority"] = "balanced"
    # Anthropic→OpenAI 翻译时，为带 tool_calls 的 assistant 历史消息补 reasoning_content 字段：
    # DeepSeek 在带 tools 时强制要求回传 reasoning_content，缺失会 400；若上游严格拒绝未知字段可设为 false
    inject_reasoning_content: bool = True


class CacheConfig(BaseModel):
    # 相同的 chat 请求（model + messages + 采样参数）在 TTL 内直接返回缓存，省上游额度
    enabled: bool = True
    ttl: int = 300
    max_items: int = 500


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    # 需要额外导入的插件模块（dotted path），模块内用 @register_adapter 注册适配器
    plugins: list[str] = Field(default_factory=list)
    # 每个适配器类型的全局默认配置；渠道自己的 config 优先级更高
    adapters: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def adapter_defaults(self, type_name: str) -> dict[str, Any]:
        return dict(self.adapters.get(type_name, {}))


def _apply_env_overrides(cfg: AppConfig) -> AppConfig:
    """允许用环境变量覆盖少量关键项，方便 Docker 部署。"""
    if v := os.environ.get("REVGATE_HOST"):
        cfg.server.host = v
    if v := os.environ.get("REVGATE_PORT"):
        cfg.server.port = int(v)
    if v := os.environ.get("REVGATE_ADMIN_TOKEN"):
        cfg.admin.token = v
    if v := os.environ.get("REVGATE_DATABASE_URL"):
        cfg.database.url = v
    if v := os.environ.get("REVGATE_BALANCE_STRATEGY"):
        cfg.gateway.balance_strategy = v  # type: ignore[assignment]
    if v := os.environ.get("REVGATE_CORS_ORIGINS"):
        # 逗号分隔，例如 "https://a.com,https://b.com"；"*" 表示任意来源
        cfg.server.cors_origins = [x.strip() for x in v.split(",") if x.strip()]
    return cfg


def load_config(path: str | os.PathLike[str] | None = None) -> AppConfig:
    """读取配置文件；文件不存在时用默认值。"""
    cfg = AppConfig()
    if path is not None:
        p = Path(path)
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            cfg = AppConfig.model_validate(data)
    return _apply_env_overrides(cfg)


def ensure_data_dir(db_url: str) -> None:
    """sqlite 的相对路径目录不存在时先建好，否则启动会报 unable to open database file。"""
    if not db_url.startswith("sqlite"):
        return
    # 形如 sqlite+aiosqlite:///./data/revgate.db
    raw = db_url.split("///", 1)[-1]
    if raw in ("", ":memory:"):
        return
    Path(raw).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)