"""纯标准库的对称加密小工具：用于保存「可逆的登录凭据」（如 DeepSeek 邮箱/密码）以便自动续期。

不引入第三方依赖：PBKDF2 派生密钥 + HMAC-SHA256 计数器流加密 + HMAC 完整性校验。
密文格式：``enc:v1:<base64url(nonce|ct|tag)>``；密钥不对或密文被改过返回 None。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

_PREFIX = "enc:v1:"
_SALT = b"revgate-secretbox-v1"


def derive_key(seed: str | bytes) -> bytes:
    if isinstance(seed, str):
        seed = seed.encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", seed, _SALT, 10_000, dklen=32)


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def encrypt_text(plain: str, key: bytes) -> str:
    data = (plain or "").encode("utf-8")
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(data, _keystream(key, nonce, len(data))))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")
    return _PREFIX + blob


def decrypt_text(blob: str, key: bytes) -> str | None:
    if not blob or not str(blob).startswith(_PREFIX):
        return None
    try:
        raw = base64.urlsafe_b64decode(str(blob)[len(_PREFIX):].encode("ascii"))
    except Exception:  # noqa: BLE001
        return None
    if len(raw) < 16 + 32:
        return None
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    expect = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        return None
    ks = _keystream(key, nonce, len(ct))
    try:
        return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return None
