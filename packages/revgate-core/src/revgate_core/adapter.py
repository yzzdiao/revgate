"""适配器协议与注册表。

新写一个适配器只需要：
1. 继承 Adapter，设置 type_name / description / config_template
2. 实现 test() 与 chat()
3. 用 @register_adapter 注册（或者在 config.yaml 的 plugins 里用 dotted path 导入模块）
"""
from __future__ import annotations

import importlib
import sys
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar


class AdapterError(Exception):
    """适配器内部错误：上游异常、鉴权失败、响应解析失败等，均可统一抛出它。"""


@dataclass
class ChatRequest:
    """统一的内部请求模型（与 OpenAI chat.completions 对齐的一小部分字段）。"""

    model: str
    messages: list[dict[str, Any]]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    # 其他未消费的 OpenAI 字段原样透传给适配器
    extra: dict[str, Any] = field(default_factory=dict)

    _KNOWN = ("model", "messages", "stream", "temperature", "max_tokens")

    @classmethod
    def from_openai_payload(cls, payload: dict[str, Any]) -> "ChatRequest":
        extra = {k: v for k, v in payload.items() if k not in cls._KNOWN}
        return cls(
            model=payload.get("model", ""),
            messages=payload.get("messages") or [],
            stream=bool(payload.get("stream", False)),
            temperature=payload.get("temperature"),
            max_tokens=payload.get("max_tokens"),
            extra=extra,
        )

    def to_openai_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "messages": self.messages}
        if self.stream:
            payload["stream"] = True
            # 让上游在流末尾带 usage（多数 OpenAI 兼容服务支持，不支持时会被忽略）
            payload.setdefault("stream_options", {"include_usage": True})
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        payload.update(self.extra)
        return payload


@dataclass
class Delta:
    """适配器吐出的统一增量；非流式响应由上层把多个 Delta 拼成一个完整响应。"""

    content: str | None = None
    reasoning: str | None = None
    # OpenAI 流式 delta.tool_calls 原样片段：{"index":0,"id":"call_x","type":"function","function":{"name":"...","arguments":"..."}}
    # 名称一般只在第一个片段出现，arguments 按片段累加
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str | None = None
    usage: dict[str, int] | None = None
    model: str | None = None

    def has_payload(self) -> bool:
        return any((self.content, self.reasoning, self.tool_calls, self.finish_reason, self.usage))


def merge_tool_call_fragments(acc: list[dict[str, Any]], fragments: list[dict[str, Any]]) -> None:
    """把流式的 tool_calls 片段按 index 合并进 acc（OpenAI message.tool_calls 形态）。"""
    for f in fragments or []:
        idx = int(f.get("index", 0) or 0)
        while len(acc) <= idx:
            acc.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
        item = acc[idx]
        if f.get("id"):
            item["id"] = f["id"]
        if f.get("type"):
            item["type"] = f["type"]
        fn = f.get("function") or {}
        name = fn.get("name")
        if name and not item["function"]["name"]:
            item["function"]["name"] = name
        args = fn.get("arguments")
        if args:
            item["function"]["arguments"] += args


class Adapter(ABC):
    type_name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    # 给管理台渲染的示例配置
    config_template: ClassVar[dict[str, Any]] = {}

    def __init__(self, config: dict[str, Any]):
        self.config = config

    # ---- 元信息 ----
    def supported_models(self) -> list[str]:
        return list(self.config.get("models") or [])

    def supports_model(self, model: str) -> bool:
        """是否认这个模型名。默认严格成员判断；带兜底模型的适配器可覆盖为放行任意名。"""
        return model in self.supported_models()

    @classmethod
    def config_hint(cls) -> str:
        return " / ".join(f"{k}" for k in cls.config_template) or "无配置项"

    @classmethod
    def config_comment(cls) -> str:
        """给管理台/文档展示的配置说明：默认取适配器类 docstring 的第一段。"""
        doc = (cls.__doc__ or "").strip()
        return doc.split("\n\n")[0].strip() if doc else ""

    # ---- 能力声明（选渠道时硬过滤 + 管理台展示；可覆写为 classmethod 或普通方法）----
    @classmethod
    def function_call_supported(cls) -> bool:
        """是否支持 OpenAI function/tool calling。带 tools 的请求只会路由到声明为 True 的渠道。"""
        return True

    @classmethod
    def emulated_function_call(cls) -> bool:
        """是否支持用「提示词模拟」补上 function calling（适配器本身没有 tools 协议时）。

        为 True 时，网关会把 tools 编译成系统提示，再把模型输出的 <tool_call> 块解析回标准
        OpenAI tool_calls，客户端无需改动；渠道配置里可用 tool_emulation: false 关闭。
        """
        return False

    @classmethod
    def stream_mode_supported(cls) -> bool:
        """是否原生支持流式增量。为 False 时适配器整包返回一个 Delta，由网关按流式逐块下发。"""
        return True

    @classmethod
    def multi_round_supported(cls) -> bool:
        """是否支持多轮对话（依赖会话状态的适配器在本类内部维护会话，对外仍是多轮语义）。"""
        return True

    @classmethod
    def supported_path(cls) -> str:
        """该适配器服务的对外协议路径；网关内部统一成 ChatRequest，恒为 /v1/chat/completions。"""
        return "/v1/chat/completions"

    # ---- 能力接口 ----
    @abstractmethod
    async def test(self) -> tuple[bool, str]:
        """心跳/手动检测：返回 (是否可用, 描述)。不要抛异常，失败也返回 (False, 原因)。"""

    @abstractmethod
    def chat(self, req: ChatRequest) -> AsyncIterator[Delta]:
        """核心：按增量吐出 Delta。失败时直接 raise AdapterError。"""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, type[Adapter]] = {}
# 热重载期间允许同名覆盖（模块 reload 会生成新的类对象）
_RELOADING: bool = False


def register_adapter(cls: type[Adapter]) -> type[Adapter]:
    """类装饰器：把适配器登记到全局注册表。"""
    name = cls.type_name
    if not name:
        raise ValueError(f"{cls.__name__} 没有设置 type_name")
    if name in _REGISTRY and _REGISTRY[name] is not cls and not _RELOADING:
        raise ValueError(f"适配器类型重复注册: {name}")
    _REGISTRY[name] = cls
    return cls


def get_adapter_class(type_name: str) -> type[Adapter]:
    if type_name not in _REGISTRY:
        raise KeyError(f"未知适配器类型: {type_name}，可选: {sorted(_REGISTRY)}")
    return _REGISTRY[type_name]


def adapter_info(cls: type[Adapter], name: str | None = None) -> dict[str, Any]:
    """适配器元信息 + 能力声明（管理台与 /admin/api/adapters 共用）。"""
    return {
        "type": name or cls.type_name,
        "description": cls.description,
        "config_template": cls.config_template,
        "config_hint": cls.config_hint(),
        "config_comment": cls.config_comment(),
        "capabilities": {
            "function_call": bool(cls.function_call_supported()),
            "emulated_function_call": bool(cls.emulated_function_call()),
            "stream": bool(cls.stream_mode_supported()),
            "multi_round": bool(cls.multi_round_supported()),
            "supported_path": cls.supported_path(),
        },
    }


def list_adapters() -> list[dict[str, Any]]:
    return [adapter_info(cls, name) for name, cls in sorted(_REGISTRY.items())]


def load_plugins(module_paths: list[str]) -> None:
    """按 dotted path 导入插件模块，导入过程即完成 @register_adapter 注册。"""
    for path in module_paths:
        try:
            importlib.import_module(path)
        except Exception as e:  # 插件坏了不影响主服务启动，但要明确打日志
            raise RuntimeError(f"加载插件 {path} 失败: {e}") from e


def reload_adapters(extra_modules: list[str] | None = None) -> list[str]:
    """热重载所有已注册适配器所在的模块（含 config.plugins），不重启进程即可生效。

    适配器是「每次请求新建实例」，所以 reload 完成后下一个请求就用新类；
    现有渠道的配置不受影响。返回重载后的适配器类型列表。
    """
    global _RELOADING
    modules = {cls.__module__ for cls in _REGISTRY.values()}
    modules.update(extra_modules or [])
    _RELOADING = True
    try:
        for name in sorted(modules):
            try:
                if name in sys.modules:
                    importlib.reload(sys.modules[name])
                else:
                    importlib.import_module(name)
            except Exception as e:
                raise RuntimeError(f"重载适配器模块 {name} 失败: {e}") from e
    finally:
        _RELOADING = False
    return sorted(_REGISTRY)