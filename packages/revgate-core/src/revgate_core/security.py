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

def hash_password(password: str, salt: str | None = None) -> str:
    """PBKDF2-HMAC-SHA256 口令哈希，格式 pbkdf2_sha256$迭代次数$salt$hash。"""
    import secrets as _secrets

    salt = salt or _secrets.token_hex(16)
    iterations = 200_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations)
        ).hex()
        return hmac.compare_digest(calc, digest)
    except Exception:  # noqa: BLE001
        return False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)
