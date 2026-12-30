"""管理 API 的请求/响应模型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ChannelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    type: str = Field(min_length=1, max_length=64)
    config: dict[str, Any] = Field(default_factory=dict)
    models: list[str] | None = None  # 不填则取适配器的 supported_models()
    # 客户端模型名 → 上游模型名（映射的键也算渠道可接的模型名；选中后把请求里的 model 改写成值）
    model_mapping: dict[str, str] = Field(default_factory=dict)
    priority: int = 10
    weight: int = Field(default=1, ge=1)
    max_concurrency: int = Field(default=0, ge=0)
    enabled: bool = True
    # 渠道归属用户 id；不填 = 系统共享渠道（所有用户的 Key 都可用）
    owner_user_id: int | None = None


class ChannelUpdate(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    models: list[str] | None = None
    model_mapping: dict[str, str] | None = None
    priority: int | None = None
    weight: int | None = Field(default=None, ge=1)
    max_concurrency: int | None = Field(default=None, ge=0)
    enabled: bool | None = None
    owner_user_id: int | None = None


class KeyCreate(BaseModel):
    name: str = Field(default="", max_length=64)
    quota_tokens: int = Field(default=0, ge=0)  # 0 = 不限额
    rpm_limit: int = Field(default=0, ge=0)     # 0 = 不限速


class KeyUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    quota_tokens: int | None = Field(default=None, ge=0)
    rpm_limit: int | None = Field(default=None, ge=0)