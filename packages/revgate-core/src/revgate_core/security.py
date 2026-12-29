"""令牌与口令相关的纯函数工具。"""
from __future__ import annotations

import hashlib
import hmac
import secrets


def new_api_key(prefix: str = "sk-rev") -> str:
    """生成一个明文 API Key，只在创建时返回一次，库里只存哈希。"""
    return f"{prefix}-{secrets.token_urlsafe(32)}"


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def mask_key(raw_key: str) -> str:
    """给管理台展示用：只露头尾，中间打码。"""
    if len(raw_key) <= 14:
        return raw_key[:4] + "***"
    return f"{raw_key[:10]}...{raw_key[-4:]}"


def safe_equals(a: str, b: str) -> bool:
    """常量时间比较，避免管理口令被时序探测。"""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))