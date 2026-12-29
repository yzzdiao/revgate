"""渠道选择：按优先级排序，同优先级轮询（round-robin）实现负载均衡。"""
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
        self._rr: dict[str, int] = {}

    def candidates(self, channels: list, model: str) -> list:
        """返回按尝试顺序排好的候选渠道列表。

        规则：
        - 只要 enabled 且 healthy 且 models 里声明了该模型
        - priority 小的排前面（主渠道 priority=1，备用=10）
        - 同一 priority 内部按请求次数轮转，均摊流量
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
                n = self._rr.get(model, 0)
                self._rr[model] = n + 1
                k = n % len(group)
                group = group[k:] + group[:k]
            result.extend(group)
            i = j
        return result