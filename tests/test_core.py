"""核心纯逻辑测试：注册表、负载均衡、请求模型。"""
from __future__ import annotations

import pytest

from revgate_core import Adapter, ChatRequest, list_adapters, register_adapter
from revgate_core.adapter import get_adapter_class
from revgate_core.balancer import Balancer
from revgate_core.models import Channel


def test_builtin_adapters_registered():
    import revgate_adapters  # noqa: F401

    types = {a["type"] for a in list_adapters()}
    assert {"mock-echo", "openai-compat", "web-session"} <= types


def test_duplicate_registration_rejected():
    with pytest.raises(ValueError):
        @register_adapter
        class Dup(Adapter):
            type_name = "mock-echo"  # 已存在

            async def test(self):
                return True, ""

            def chat(self, req):
                raise NotImplementedError


def test_unknown_adapter_raises_keyerror():
    with pytest.raises(KeyError):
        get_adapter_class("no-such-adapter")


def test_chat_request_roundtrip_keeps_extra_fields():
    payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": ["\n"],
    }
    req = ChatRequest.from_openai_payload(payload)
    assert req.model == "m" and req.stream and req.temperature == 0.2
    assert req.extra == {"top_p": 0.9, "stop": ["\n"]}
    out = req.to_openai_payload()
    assert out["stream"] is True and out["top_p"] == 0.9


def _ch(id_, priority, models=("m",), healthy=True, enabled=True):
    return Channel(id=id_, name=f"c{id_}", type="mock-echo", config="{}", models=__import__("json").dumps(list(models)),
                   priority=priority, enabled=enabled, healthy=healthy)


def test_balancer_filters_and_orders_by_priority():
    b = Balancer()
    chs = [_ch(1, 10), _ch(2, 1), _ch(3, 5, models=("other",)), _ch(4, 1, healthy=False), _ch(5, 1, enabled=False)]
    ids = [c.id for c in b.candidates(chs, "m")]
    assert ids == [2, 1]


def test_balancer_round_robin_within_same_priority():
    b = Balancer()
    chs = [_ch(1, 1), _ch(2, 1), _ch(3, 1)]
    firsts = [[c.id for c in b.candidates(chs, "m")][0] for _ in range(6)]
    assert firsts == [1, 2, 3, 1, 2, 3]