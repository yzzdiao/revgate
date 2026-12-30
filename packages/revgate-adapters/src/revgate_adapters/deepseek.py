"""DeepSeek 官方 API 专用适配器（复用 OpenAICompatAdapter 的流式解析，只覆盖默认值与请求体钩子）。

DeepSeek 官方文档（2026-12）要点：
- OpenAI 格式 base_url：https://api.deepseek.com（也兼容 /v1 后缀）
- Anthropic 格式 base_url：https://api.deepseek.com/anthropic（本网关在前端做 Anthropic→OpenAI 翻译，渠道仍用本适配器）
- 模型：`deepseek-flash`（1M 上下文 / 支持图像 / 便宜）、`deepseek-v4-pro`（1M 上下文，不支持图像）
- 思考模式默认开启、默认 effort=high；思考模式下 temperature/presence_penalty/frequency_penalty 不生效（设置了也不报错）
- 请求携带 tools 时：历史 assistant 消息必须回传 reasoning_content，否则 API 返回 400
  （本网关的 Anthropic 翻译层会把客户端的 thinking 块还原为 reasoning_content）
"""
from __future__ import annotations

from typing import Any

from revgate_core.adapter import ChatRequest, register_adapter

from .openai_compat import OpenAICompatAdapter

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODELS = ["deepseek-flash", "deepseek-v4-pro"]
# 渠道 config 没写时的默认思考设置（config_template 只是管理台示例，不会自动合并进渠道配置）
DEFAULT_THINKING: dict[str, str] = {"type": "enabled"}
DEFAULT_REASONING_EFFORT = "high"


@register_adapter
class DeepSeekAdapter(OpenAICompatAdapter):
    type_name = "deepseek"
    description = "DeepSeek 官方 API 专用（默认 https://api.deepseek.com/v1，支持 thinking / reasoning_effort / tools 透传）"
    config_template = {
        "api_key": "sk-你的DeepSeek官方Key",
        "base_url": DEFAULT_BASE_URL,
        "models": DEFAULT_MODELS,
        # 渠道级默认思考设置；请求里自带 thinking / reasoning_effort 时以请求为准
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
    }

    def _base_url(self) -> str:
        base = str(self.config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        if base == "https://api.deepseek.com":  # 允许只填域名，统一补 /v1
            return "https://api.deepseek.com/v1"
        return base

    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or DEFAULT_MODELS)

    def _build_payload(self, req: ChatRequest) -> dict[str, Any]:
        payload = req.to_openai_payload()
        # 渠道级默认值（请求显式传入时以请求为准；渠道 config 里写 thinking: null / false 可关闭默认注入）
        thinking = self.config.get("thinking", DEFAULT_THINKING)
        effort = self.config.get("reasoning_effort", DEFAULT_REASONING_EFFORT)
        if "thinking" not in payload and thinking:
            payload["thinking"] = thinking
        if "reasoning_effort" not in payload and effort:
            payload["reasoning_effort"] = effort
        return payload