"""v0.7.3 会话复用增强测试。"""

from revgate_adapters.session import ConversationStore, assistant_matches, conversation_fingerprint


def test_assistant_matches_tolerates_whitespace_and_suffix():
    assert assistant_matches("a  b\nc", "a b c")
    assert not assistant_matches("完全不同", "hello world 1234567890")
    long = "这是一段足够长的回答，用于验证前缀包含的宽松匹配逻辑，避免客户端截断导致新开会话"
    assert assistant_matches(long + "  ", long)
    assert assistant_matches(long + "（续）", long)


def test_reuse_with_whitespace_diff_keeps_same_remote_session():
    store = ConversationStore()
    msgs = [{"role": "user", "content": "hi"}]
    p1 = store.plan_turn(msgs)
    assert p1.is_new_remote_session and p1.prompt.endswith("hi")
    store.commit(p1, remote_session_id="remote-1", parent_message_id="m1", assistant_text="hello world")

    msgs2 = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello\n  world "},
        {"role": "user", "content": "again"},
    ]
    p2 = store.plan_turn(msgs2)
    assert not p2.is_new_remote_session
    assert p2.record.remote_session_id == "remote-1"
    assert p2.prompt == "again"


def test_explicit_conversation_id_reuses_even_if_first_user_changes():
    store = ConversationStore()
    p1 = store.plan_turn([{"role": "user", "content": "第一句"}], conversation_id="conv-abc")
    store.commit(p1, remote_session_id="remote-9", parent_message_id=None, assistant_text="ok")
    p2 = store.plan_turn(
        [
            {"role": "system", "content": "be nice"},
            {"role": "user", "content": "第一句（带前缀）"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "第二句"},
        ],
        conversation_id="conv-abc",
    )
    assert not p2.is_new_remote_session
    assert p2.record.remote_session_id == "remote-9"
    assert p2.prompt == "第二句"
    assert conversation_fingerprint([], "conv-abc").startswith("cid:")


def test_sticky_single_turn_reuses_last_session():
    store = ConversationStore()
    p1 = store.plan_turn([{"role": "user", "content": "topic A"}])
    store.commit(p1, remote_session_id="remote-A", parent_message_id=None, assistant_text="answer A")
    p2 = store.plan_turn([{"role": "user", "content": "follow up"}], sticky_single_turn=True)
    assert not p2.is_new_remote_session
    assert p2.record.remote_session_id == "remote-A"
    assert p2.prompt == "follow up"
    # 关闭粘性时仍是新会话
    p3 = store.plan_turn([{"role": "user", "content": "independent"}], sticky_single_turn=False)
    assert p3.is_new_remote_session
