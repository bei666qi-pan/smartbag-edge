#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from conversation_context import (
    ConversationContext,
    ContextPolicy,
    is_ephemeral_user_query,
    is_near_duplicate,
    is_refusal_or_polluted,
    policy_max_rounds,
    resolve_context_policy,
)


def test_refusal_not_recorded():
    ctx = ConversationContext(max_rounds=3)
    ok = ctx.record("讲个黄色笑话", "抱歉，我无法提供这类内容。")
    assert not ok
    assert len(ctx) == 0


def test_strip_user_on_refusal_loop():
    ctx = ConversationContext(max_rounds=3)
    ctx.turns = [
        {"role": "user", "content": "违规词测试"},
        {"role": "assistant", "content": "抱歉，我无法回答该问题。"},
    ]
    ctx.record("再来一次", "抱歉，我无法回答该问题。")
    assert len(ctx) == 0


def test_duplicate_assistant_skipped():
    ctx = ConversationContext(max_rounds=3)
    ctx.record("讲个笑话", "我是小乐。")
    n = len(ctx)
    assert n == 2
    ctx.record("再说一遍", "我是小乐。")
    assert len(ctx) == n


def test_stateless_messages_only_system_user():
    ctx = ConversationContext(max_rounds=2)
    ctx.record("天气怎么样", "今天晴天。")
    msgs = ctx.build_messages("sys", "你好", policy=ContextPolicy.STATELESS)
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user"]
    assert "今天晴天" not in str(msgs)


def test_short_policy_one_round():
    ctx = ConversationContext(max_rounds=2)
    ctx.record("a", "b1")
    ctx.record("c", "d1")
    ctx.record("e", "f1")
    hist = ctx.history_for_prompt("g", policy=ContextPolicy.SHORT)
    assert len(hist) == 2
    assert hist[0]["content"] == "e"


def test_clear():
    ctx = ConversationContext()
    ctx.record("x", "y")
    ctx.clear()
    assert ctx.turn_count() == 0


def test_ephemeral_no_record():
    ctx = ConversationContext()
    assert is_ephemeral_user_query("你好")
    assert not ctx.record("你好", "嗨。")
    assert len(ctx) == 0


def test_resolve_policy_greeting():
    assert resolve_context_policy("你好", route_cloud=False) == ContextPolicy.STATELESS.value


def test_resolve_policy_complex_cloud():
    q = "简单介绍一下杭州的历史和文化"
    assert resolve_context_policy(q, route_cloud=True) == ContextPolicy.SESSION.value


def test_near_duplicate():
    assert is_near_duplicate("我是小乐。", "我是小乐")


def test_policy_max_rounds():
    assert policy_max_rounds(ContextPolicy.STATELESS) == 0
    assert policy_max_rounds(ContextPolicy.SHORT) == 1


def test_refusal_detector():
    assert is_refusal_or_polluted("抱歉，我暂时无法回答。")
