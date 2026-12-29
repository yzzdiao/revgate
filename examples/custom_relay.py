"""自定义插件适配器示例：继承 openai-compat，加一层自己的鉴权头与路径前缀。

用法：
  1. 把本文件所在目录加进 PYTHONPATH，或把本文件复制进你自己的包里
  2. config.yaml 里配置：
       plugins:
         - examples.custom_relay
  3. 管理台新增渠道，适配器类型选 `my-relay`
"""
from __future__ import annotations

import httpx

from revgate_adapters.openai_compat import OpenAICompatAdapter
from revgate_core import register_adapter


@register_adapter
class MyRelayAdapter(OpenAICompatAdapter):
    type_name = "my-relay"
    description = "示例插件：在 openai-compat 基础上加自定义头与固定路径前缀"
    config_template = {
        "base_url": "https://relay.example.com",
        "api_key": "sk-xxx",
        "models": ["my-model"],
        "extra_headers": {"X-App-Id": "revgate"},
    }

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        extra = self.config.get("extra_headers") or {}
        if isinstance(extra, dict):
            headers.update({str(k): str(v) for k, v in extra.items()})
        return headers

    def _client(self) -> httpx.AsyncClient:
        # 示例：演示怎么改超时/传输，实际按需扩展
        timeout = float(self.config.get("timeout", 120))
        return httpx.AsyncClient(timeout=timeout, transport=self.config.get("_transport"))