"""管理 API 的请求/响应模型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ChannelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    type: str = Field(min_length=1, max_length=64)
    config: dict[str, Any] = Field(default_factory=dict)
    models: list[str] | None = None  # 不填则取适配器的 supported_models()
    priority: int = 10
    enabled: bool = True


class ChannelUpdate(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    models: list[str] | None = None
    priority: int | None = None
    enabled: bool | None = None


class KeyCreate(BaseModel):
    name: str = Field(default="", max_length=64)


class KeyUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None