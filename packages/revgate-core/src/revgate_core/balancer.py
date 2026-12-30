"""渠道选择：硬过滤（启用/健康/模型/能力）→ 按优先级分层 → 层内按策略排序。

两种层内策略（config.gateway.balance_strategy）：

1. ``balanced``（默认，借鉴 free-one-api 的 evaluate 打分思路）：
   按「最近使用时间 + 在途请求数 × 5 秒」升序，最小者优先。
   - 从未用过的渠道 last_used=0，最先被选中；
   - 刚被用过的渠道 last_used 接近 now，排到后面，于是请求自然在各渠道间轮转；
   - 在途请求每个 +5 秒惩罚，正忙的渠道自动靠后（近似「最少连接」）。
   适合网页会话型逆向渠道：别连着打同一个网页会话，天然错峰。
   与 free-one-api 的差异：它把时间量化成 5 秒桶且同分随机，这里用精确时间戳、同分按渠道 id 稳定排序，便于测试复现。

2. ``priority``（平滑加权轮询 smooth WRR，Nginx 算法）：
   每次选择前每个渠道 current += weight；取 current 最大的作为首选；被选中者 current -= total_weight。
   权重都为 1 时退化成严格轮流；权重 3:1 时每 4 次必出 3 次 A、1 次 B。适合官方 API 多 Key 池。

如果首选渠道失败，同一优先级组内的其他渠道会按排序结果作为后备继续尝试。
"""
from __future__ import annotations

import json
import time
from typing import Any


def channel_model_list(channel) -> list[str]:
    """渠道显式声明的模型列表（channels.models 列）。"""
    try:
        models = json.loads(channel.models or "[]")
    except (TypeError, ValueError):
        models = []
    return [m for m in models if isinstance(m, str) and m]


def channel_model_mapping(channel) -> dict[str, str]:
    """渠道的「客户端模型名 → 上游模型名」映射（channels.model_mapping 列）。"""
    try:
        mapping = json.loads(getattr(channel, "model_mapping", "{}") or "{}")
    except (TypeError, ValueError):
        mapping = {}
    if not isinstance(mapping, dict):
        return {}
    return {str(k): str(v) for k, v in mapping.items() if isinstance(k, str) and k and isinstance(v, str) and v}


def channel_model_names(channel) -> list[str]:
    """该渠道对外暴露的全部模型名：models 列表 ∪ model_mapping 的键（去重、保序）。"""
    names = list(channel_model_list(channel))
    for key in channel_model_mapping(channel):
        if key not in names:
            names.append(key)
    return names


def channel_accepts_model(channel, model: str) -> bool:
    """渠道是否接这个客户端模型名：在 models 列表里，或是 model_mapping 的某个键。"""
    if model in channel_model_list(channel):
        return True
    return model in channel_model_mapping(channel)


def resolve_upstream_model(channel, model: str) -> str:
    """选中渠道后，把客户端模型名按 model_mapping 改写成上游模型名；没映射就原样返回。"""
    return channel_model_mapping(channel).get(model, model)


class Balancer:
    def __init__(self) -> None:
        # (model, channel_id) -> 当前平滑权重（仅 priority 策略使用）
        self._cur: dict[tuple[str, int], int] = {}
        # channel_id -> 最近一次开始服务的时间戳（monotonic 秒，仅 balanced 策略使用）
        self._last_used: dict[int, float] = {}

    # ---- balanced 策略的状态 ----
    def mark_used(self, channel_id: int, now: float | None = None) -> None:
        self._last_used[channel_id] = time.monotonic() if now is None else now

    def reset_channel(self, channel_id: int) -> None:
        self._last_used.pop(channel_id, None)

    def _balanced_order(self, group: list, inflight: dict[int, int] | None, now: float) -> list:
        inflight = inflight or {}

        def key(ch):
            last = self._last_used.get(ch.id, 0.0)
            busy = int(inflight.get(ch.id, 0) or 0)
            # 在途请求每个按 5 秒惩罚：等价于「假装它 5 秒前才用过」，越忙越靠后
            return (last + busy * 5.0, ch.id)

        return sorted(group, key=key)

    def _pick_weighted(self, group: list, model: str):
        total = 0
        best = None
        for ch in group:
            w = max(1, int(getattr(ch, "weight", 1) or 1))
            total += w
            cur = self._cur.get((model, ch.id), 0) + w
            self._cur[(model, ch.id)] = cur
            if best is None or cur > self._cur[(model, best.id)]:
                best = ch
        self._cur[(model, best.id)] -= total
        return best

    def candidates(
        self,
        channels: list,
        model: str,
        *,
        strategy: str = "priority",
        inflight: dict[int, int] | None = None,
        now: float | None = None,
    ) -> list:
        """返回按尝试顺序排好的候选渠道列表。

        规则：
        - 只保留 enabled 且 healthy 且接受该模型（models 有它 或 model_mapping 有它的键）
        - priority 小的排前面（主渠道 priority=1，备用=10）
        - 同一 priority 内部：
            strategy="balanced" → 按 (last_used + 5×inflight, id) 升序
            strategy="priority" → 平滑加权轮询选首选，其余渠道作为后备
        """
        eligible = [
            c for c in channels
            if c.enabled and c.healthy and channel_accepts_model(c, model)
        ]
        eligible.sort(key=lambda c: (c.priority, c.id))

        result: list = []
        i = 0
        while i < len(eligible):
            j = i
            while j < len(eligible) and eligible[j].priority == eligible[i].priority:
                j += 1
            group = eligible[i:j]
            if len(group) > 1:
                if strategy == "balanced":
                    group = self._balanced_order(group, inflight, time.monotonic() if now is None else now)
                else:
                    first = self._pick_weighted(group, model)
                    group = [first] + [c for c in group if c is not first]
            result.extend(group)
            i = j
        return result