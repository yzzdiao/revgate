"""会话型逆向适配器的公共骨架：远端会话复用 + 增量 prompt 规划。

网页版 LLM 的私有接口通常长这样：一个对话有一个 ``chat_session_id``，每次发消息要带
``parent_message_id``（上一条回复的 id）。而 OpenAI 客户端每次都会把**完整历史**发过来。
如果每轮都新建远端会话，网页端上下文就断了；如果每轮都把完整历史当 prompt 重发，
不但浪费配额，网页模型还会把历史当"引用文本"而不是对话。

所以需要一个判定：这次请求能不能沿用上次那个远端会话？
判据（沿用 free-one-api / aelius 适配器的做法）：

1. 首条 user 消息一致（同一个对话主题才会命中同一个记录）；
2. 客户端回放的「上一条 assistant 消息」**等于**我们上一轮返回的 assistant 正文
   （说明客户端没篡改/没切换分支，确实是同一对话的延续）；
3. 最后一条消息是 user（这一轮要发给上游的就是它）。

满足 → 复用记录里的 remote_session_id + parent_message_id，**只发最后一条 user 文本**；
否则 → 新建远端会话，把整理后的完整历史（System/User/Assistant/Tool 标签拼接）作为首次 prompt 发出去。

状态只存在进程内存里（适配器实例随渠道缓存存活）。多 worker 部署时每个进程各自维护会话，
文档里要写清这一限制；需要跨进程共享时可把 ConversationStore 换成 Redis 实现。
"""
from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any


def text_of(content: Any) -> str:
    """把 OpenAI message.content（可能是 str 或 [{type:text,text:...}] 列表）拍平成纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "".join(parts)
    return str(content)


def flatten_messages(messages: list[dict[str, Any]]) -> str:
    """把完整 OpenAI 历史拼成一段适合直接发给网页对话的 prompt（最后一段是当前 User）。"""
    parts: list[str] = []
    for m in messages or []:
        role = str(m.get("role") or "user")
        text = text_of(m.get("content")).strip()
        if not text:
            continue
        if role == "system" or role == "developer":
            parts.append(f"System:\n{text}")
        elif role == "assistant":
            label = "Assistant"
            if m.get("tool_calls"):
                import json as _json

                label = "Assistant (tool_call)"
                text = text + "\n" + _json.dumps(m["tool_calls"], ensure_ascii=False)
            parts.append(f"{label}:\n{text}")
        elif role == "tool":
            parts.append(f"Tool result:\n{text}")
        else:
            parts.append(f"User:\n{text}")
    return "\n\n".join(parts)


def normalize_text(text: str) -> str:
    """归一化文本用于比对：去掉零宽字符、压缩连续空白、去首尾空白。"""
    if not text:
        return ""
    t = str(text).replace("\u200b", "").replace("\ufeff", "")
    return " ".join(t.split())


def assistant_matches(client_prev: str, last_assistant: str) -> bool:
    """客户端回放的 assistant 正文是否等于我们上一轮返回的正文。

    允许空白差异与客户端截断/补尾（长度 ≥20 时前缀包含也算同一轮），
    避免因为换行、markdown 尾随空格导致每轮都新建远端会话。
    """
    a = normalize_text(client_prev)
    b = normalize_text(last_assistant)
    if not a or not b:
        return a == b
    if a == b:
        return True
    if len(a) >= 20 and len(b) >= 20 and (a.startswith(b) or b.startswith(a)):
        return True
    return False


def conversation_fingerprint(messages: list[dict[str, Any]], conversation_id: str | None = None) -> str:
    """对话指纹：优先用客户端显式传的 conversation_id（chat_id/session_id），
    否则用首条 user 消息的 sha1（同主题对话才会落到同一个会话槽）。"""
    if conversation_id:
        return "cid:" + hashlib.sha1(str(conversation_id).encode("utf-8")).hexdigest()
    for m in messages or []:
        if str(m.get("role")) == "user":
            return hashlib.sha1(text_of(m.get("content")).encode("utf-8")).hexdigest()
    return hashlib.sha1(b"empty").hexdigest()


def last_assistant_text(messages: list[dict[str, Any]]) -> str | None:
    """倒数第二条消息是 assistant 时返回其正文，否则 None。"""
    if len(messages or []) < 2:
        return None
    prev = messages[-2]
    if str(prev.get("role")) != "assistant":
        return None
    return text_of(prev.get("content")).strip()


@dataclass
class ConversationRecord:
    """一条远端会话的本地映射。"""

    fingerprint: str
    remote_session_id: str | None = None
    # 下一轮要带的 parent_message_id（上一轮回复的远端 message id）
    parent_message_id: Any = None
    # 上一轮我们返回给客户端的 assistant 正文（用于判断能否续用）
    last_assistant: str = ""
    turns: int = 0
    updated_at: float = field(default_factory=time.time)


@dataclass
class TurnPlan:
    """一次请求的会话决策结果。"""

    reuse: bool
    prompt: str
    record: ConversationRecord
    is_new_remote_session: bool


class ConversationStore:
    """按指纹索引的 LRU 会话记录表（容量 max_sessions，默认 8，与 free-one-api 的 aelius 适配器同量级）。"""

    def __init__(self, max_sessions: int = 8):
        self.max_sessions = max(1, int(max_sessions or 8))
        self._records: "OrderedDict[str, ConversationRecord]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._records)

    def get(self, fingerprint: str) -> ConversationRecord | None:
        rec = self._records.get(fingerprint)
        if rec is not None:
            self._records.move_to_end(fingerprint)
        return rec

    def put(self, record: ConversationRecord) -> None:
        self._records[record.fingerprint] = record
        self._records.move_to_end(record.fingerprint)
        while len(self._records) > self.max_sessions:
            self._records.popitem(last=False)

    def drop(self, fingerprint: str) -> None:
        self._records.pop(fingerprint, None)

    def clear(self) -> None:
        self._records.clear()

    def plan_turn(
        self,
        messages: list[dict[str, Any]],
        *,
        conversation_id: str | None = None,
        sticky_single_turn: bool = False,
        prefer_continue: bool = False,
    ) -> TurnPlan:
        """判断本轮能否续用旧远端会话，并给出要发给上游的 prompt。

        - ``conversation_id``：客户端显式给的对话 id（chat_id/session_id），有则优先按它挂会话槽；
        - ``sticky_single_turn``：客户端每次只发一条 user 消息（不带历史）时，
          沿用最近一条远端会话，保证始终在同一个网页会话里聊下去；
        - ``prefer_continue``：本轮是「工具调用回合」（客户端把上一轮的工具结果发回来），
          这种回放的 assistant 正文往往是 tool_calls 而非文本，比对不上，直接续用最近会话。
        """
        msgs = [m for m in (messages or []) if isinstance(m, dict)]
        fp = conversation_fingerprint(msgs, conversation_id)
        rec = self.get(fp)
        tail = msgs[-1] if msgs else {}
        tail_is_user = str(tail.get("role")) == "user"
        assistant_prev = last_assistant_text(msgs)
        last_user = text_of(tail.get("content"))

        can_reuse = (
            rec is not None
            and bool(rec.remote_session_id)
            and tail_is_user
            and assistant_prev is not None
            and assistant_matches(assistant_prev, rec.last_assistant)
        )
        # 工具调用回合：客户端只回传工具结果，assistant 正文不是文本，直接续用最近会话
        if not can_reuse and prefer_continue and tail_is_user and len(self._records) > 0:
            last_key = next(reversed(self._records))
            cont = self._records[last_key]
            if cont.remote_session_id:
                self._records.move_to_end(last_key)
                cont.turns += 1
                return TurnPlan(reuse=True, prompt=last_user, record=cont, is_new_remote_session=False)

        # 粘性单轮模式：只有一条 user 消息、没带历史时，续用最近更新的那条远端会话
        if (
            not can_reuse
            and sticky_single_turn
            and tail_is_user
            and assistant_prev is None
            and sum(1 for m in msgs if str(m.get("role")) == "user") == 1
            and len(self._records) > 0
        ):
            last_key = next(reversed(self._records))
            sticky = self._records[last_key]
            if sticky.remote_session_id:
                self._records.move_to_end(last_key)
                sticky.turns += 1
                return TurnPlan(reuse=True, prompt=last_user, record=sticky, is_new_remote_session=False)

        if can_reuse:
            rec.turns += 1
            return TurnPlan(reuse=True, prompt=last_user, record=rec, is_new_remote_session=False)

        # 新建远端会话：用一个全新记录覆盖旧槽（旧远端会话就此放弃）
        new_rec = ConversationRecord(fingerprint=fp)
        return TurnPlan(
            reuse=False,
            prompt=flatten_messages(msgs),
            record=new_rec,
            is_new_remote_session=True,
        )

    def commit(
        self,
        plan: TurnPlan,
        *,
        remote_session_id: str | None,
        parent_message_id: Any,
        assistant_text: str,
    ) -> ConversationRecord:
        """一轮成功结束后落库记录：记住远端会话 id、下一轮 parent、以及本轮答复正文。"""
        rec = plan.record
        if remote_session_id:
            rec.remote_session_id = remote_session_id
        rec.parent_message_id = parent_message_id
        rec.last_assistant = assistant_text or ""
        rec.turns += 1
        rec.updated_at = time.time()
        self.put(rec)
        return rec