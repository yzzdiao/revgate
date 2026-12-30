"""内置适配器包：导入即完成注册。"""
from . import deepseek, deepseek_web, mock_echo, openai_compat, web_session  # noqa: F401

__all__ = ["deepseek", "deepseek_web", "mock_echo", "openai_compat", "web_session"]
