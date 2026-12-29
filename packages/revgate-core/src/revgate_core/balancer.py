"""渠道选择：按优先级分层；层内按权重做平滑加权轮询（smooth weighted round-robin）。

算法同 Nginx 的 smooth WRR：
    每次选择前，每个渠道的 current += weight；取 current 最大的作为本次首选；
    被选中的渠道 current -= total_weight。
权重都为 1 时退化成严格的轮流选择；权重 3:1 时每 4 次里必出 3 次 A、1 次 B，且分布均匀。
如果首选渠道失败，同一优先级组内的其他渠道会按原顺序作为后备继续尝试。
"""
from __future__ import annotations

import json


def channel_model_list(channel) -> list[str]:
    try:
        models = json.loads(channel.models or "[]")
    except (TypeError, ValueError):
        models = []
    return [m for m in models if isinstance(m, str) and m]


class Balancer:
    def __init__(self) -> None:
        # (model, channel_id) -> 当前平滑权重
        self._cur: dict[tuple[str, int], int] = {}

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

    def candidates(self, channels: list, model: str) -> list:
        """返回按尝试顺序排好的候选渠道列表。

        规则：
        - 只保留 enabled 且 healthy 且 models 里声明了该模型
        - priority 小的排前面（主渠道 priority=1，备用=10）
        - 同一 priority 内部先按加权轮询选出首选，其余渠道作为后备
        """
        eligible = [
            c for c in channels
            if c.enabled and c.healthy and model in channel_model_list(c)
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
                first = self._pick_weighted(group, model)
                group = [first] + [c for c in group if c is not first]
            result.extend(group)
            i = j
        return result