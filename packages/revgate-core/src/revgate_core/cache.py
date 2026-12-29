"""进程内 TTL 响应缓存：相同请求在 TTL 内直接复用上一次的成功结果。"""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any


def make_cache_key(payload: dict[str, Any]) -> str:
    """从 OpenAI / Anthropic 请求体里提取语义字段生成缓存键（忽略 stream、鉴权、stream_options）。"""
    semantic = {
        "model": payload.get("model"),
        "messages": payload.get("messages"),
        "system": payload.get("system"),
        "temperature": payload.get("temperature"),
        "max_tokens": payload.get("max_tokens"),
        "top_p": payload.get("top_p"),
        "stop": payload.get("stop") or payload.get("stop_sequences"),
    }
    # 其他未知字段也参与计算，避免不同参数命中同一缓存
    skip = {"stream", "stream_options", "model", "messages", "system", "temperature", "max_tokens", "top_p", "stop", "stop_sequences"}
    extra = {k: v for k, v in payload.items() if k not in skip}
    if extra:
        semantic["_extra"] = extra
    blob = json.dumps(semantic, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class TTLCache:
    def __init__(self, ttl: int = 300, max_items: int = 500):
        self.ttl = ttl
        self.max_items = max_items
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        expire_at, value = entry
        if time.time() >= expire_at:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value: Any) -> None:
        self._data[key] = (time.time() + self.ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_items:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)