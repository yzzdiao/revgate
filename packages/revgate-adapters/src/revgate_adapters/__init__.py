"""内置适配器包：导入即完成注册。"""
from . import deepseek, deepseek_web, doubao_web, mock_echo, openai_compat, web_session, workbuddy  # noqa: F401

__all__ = ["deepseek", "deepseek_web", "doubao_web", "mock_echo", "openai_compat", "web_session", "workbuddy"]
