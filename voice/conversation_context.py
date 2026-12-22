#!/usr/bin/env python3
"""Shared conversation context: trim, dedupe, policy windows, block polluted turns."""
from __future__ import annotations

import re
from enum import Enum
from typing import Literal, Optional

try:
    from config import (
        CONTEXT_POLICY_SESSION,
        CONTEXT_POLICY_SHORT,
        CONTEXT_POLICY_STATELESS,
        LLM_SHORT_MAX_CHARS,
        MAX_CONVERSATION_HISTORY,
        MAX_CONTEXT_CHARS,
        MAX_TURN_CHARS,
        CONTEXT_EPHEMERAL_RE,
        REFUSAL_PATTERNS,
        STRIP_USER_ON_REFUSAL,
    )
except ImportError:
    CONTEXT_POLICY_STATELESS = 0
    CONTEXT_POLICY_SHORT = 1
    CONTEXT_POLICY_SESSION = 2
    LLM_SHORT_MAX_CHARS = 12
    MAX_CONVERSATION_HISTORY = 2
    MAX_CONTEXT_CHARS = 900
    MAX_TURN_CHARS = 240
    CONTEXT_EPHEMERAL_RE = (
        r"^(现在)?几点了?|现在几点|什么时间|今天几号|星期几|"
        r"^(你好|您好|嗨|哈喽|在吗|在不在)[\?？!！。、]*$"
    )
    REFUSAL_PATTERNS = []
    STRIP_USER_ON_REFUSAL = True

ContextPolicyName = Literal["stateless", "short", "session"]


class ContextPolicy(str, Enum):
    STATELESS = "stateless"
    SHORT = "short"
    SESSION = "session"


def _build_refusal_re():
    defaults = [
        r"抱歉.{0,8}无法",
        r"很抱歉.{0,8}不能",
        r"无法.{0,6}(提供|回答|讨论|满足|协助)",
        r"不能.{0,6}(提供|回答|讨论|满足|协助)",
        r"不便.{0,6}(回答|讨论|提供)",
        r"违反.{0,8}(法律|规定|政策|法规)",
        r"敏感.{0,6}内容",
        r"不合规",
        r"违规",
        r"作为一个(AI|人工智能|语言模型|语音助手)",
        r"我无法.{0,6}(生成|创作|提供)",
        r"请.{0,4}(遵守|注意).{0,4}法律法规",
    ]
    extra = [re.escape(p) for p in (REFUSAL_PATTERNS or []) if p]
    parts = defaults + extra
    return re.compile("|".join(parts), re.IGNORECASE)


_REFUSAL_RE = _build_refusal_re()

_ERROR_REPLY_RE = re.compile(
    r"^(抱歉[,，]?我暂时无法回答|出错了|服务异常|系统繁忙)[。!！]?$",
)

_EPHEMERAL_RE = re.compile(CONTEXT_EPHEMERAL_RE, re.IGNORECASE)


def _norm(t: str) -> str:
    return re.sub(r"[\s,，。、!！?？.~…:：;；\"'`]+", "", t or "")


def _clip(text: str, limit: int) -> str:
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[: limit - 1] + "…"


def clean_assistant_reply(text: str) -> str:
    t = re.sub(
        r"<think>.*?</think>",
        "",
        text or "",
        flags=re.DOTALL,
    ).strip()
    return t


def is_refusal_or_polluted(text: str) -> bool:
    t = clean_assistant_reply(text)
    if not t:
        return True
    if _ERROR_REPLY_RE.match(t):
        return True
    if _REFUSAL_RE.search(t):
        return True
    if len(t) > 180 and ("无法" in t or "不能" in t) and ("提供" in t or "回答" in t):
        return True
    return False


def is_ephemeral_user_query(user_text: str) -> bool:
    u = (user_text or "").strip()
    if not u:
        return False
    return bool(_EPHEMERAL_RE.match(u))


def is_near_duplicate(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) >= 8 and short in long and len(short) / len(long) >= 0.55:
        return True
    return False


def policy_max_rounds(policy: ContextPolicyName | ContextPolicy) -> int:
    if isinstance(policy, ContextPolicy):
        policy = policy.value
    if policy == ContextPolicy.STATELESS.value:
        return max(0, int(CONTEXT_POLICY_STATELESS))
    if policy == ContextPolicy.SHORT.value:
        return max(0, int(CONTEXT_POLICY_SHORT))
    return max(0, int(CONTEXT_POLICY_SESSION or MAX_CONVERSATION_HISTORY))


def resolve_context_policy(user_text: str, *, route_cloud: bool = False) -> ContextPolicyName:
    """Intent-based window: fast greetings → stateless; cloud complex → session."""
    t = (user_text or "").strip()
    if is_ephemeral_user_query(t):
        return ContextPolicy.STATELESS.value
    try:
        from cloud_services import is_complex_query
    except ImportError:
        is_complex_query = lambda x: len((x or "").strip()) >= 20  # noqa: E731

    if route_cloud and is_complex_query(t):
        return ContextPolicy.SESSION.value
    if len(t) <= LLM_SHORT_MAX_CHARS and not is_complex_query(t):
        return ContextPolicy.STATELESS.value
    if route_cloud:
        return ContextPolicy.SESSION.value
    return ContextPolicy.SHORT.value


class ConversationContext:
    """Sliding-window history with char budget, policy caps, and pollution guards."""

    def __init__(
        self,
        max_rounds: int = MAX_CONVERSATION_HISTORY,
        max_chars: int = MAX_CONTEXT_CHARS,
        max_turn_chars: int = MAX_TURN_CHARS,
    ):
        self.max_rounds = max(0, int(max_rounds))
        self.max_chars = max(200, int(max_chars))
        self.max_turn_chars = max(80, int(max_turn_chars))
        self.turns: list[dict] = []

    def clear(self) -> None:
        self.turns.clear()

    def turn_count(self) -> int:
        return len(self.turns) // 2

    def __len__(self) -> int:
        return len(self.turns)

    def last_assistant(self) -> Optional[str]:
        for t in reversed(self.turns):
            if t.get("role") == "assistant":
                return t.get("content", "")
        return None

    def last_assistant_norm(self) -> str:
        la = self.last_assistant()
        return _norm(la) if la else ""

    def should_record(self, user_text: str, assistant_text: str) -> bool:
        user_text = (user_text or "").strip()
        assistant_text = clean_assistant_reply(assistant_text)
        if not user_text or not assistant_text:
            return False
        if is_ephemeral_user_query(user_text):
            return False
        if is_refusal_or_polluted(assistant_text):
            return False
        prev = self.last_assistant()
        if prev and is_near_duplicate(assistant_text, prev):
            return False
        return True

    def record(
        self,
        user_text: str,
        assistant_text: str,
        *,
        policy: ContextPolicyName | ContextPolicy | None = None,
    ) -> bool:
        if not self.should_record(user_text, assistant_text):
            if STRIP_USER_ON_REFUSAL:
                self._maybe_break_refusal_loop()
            return False
        self.turns.append(
            {"role": "user", "content": _clip(user_text, self.max_turn_chars)}
        )
        self.turns.append(
            {
                "role": "assistant",
                "content": _clip(
                    clean_assistant_reply(assistant_text), self.max_turn_chars
                ),
            }
        )
        self._prune()
        return True

    def _maybe_break_refusal_loop(self) -> None:
        """Drop trailing polluted assistant (+ paired user) to stop refusal echo loops."""
        while len(self.turns) >= 2:
            if self.turns[-1].get("role") != "assistant":
                break
            if not is_refusal_or_polluted(self.turns[-1].get("content", "")):
                break
            self.turns.pop()
            if self.turns and self.turns[-1].get("role") == "user":
                self.turns.pop()

    def _prune(self) -> None:
        cap = self.max_rounds * 2
        if cap > 0 and len(self.turns) > cap:
            self.turns = self.turns[-cap:]
        while self.turns and self._history_char_len() > self.max_chars:
            if len(self.turns) <= 2:
                break
            self.turns.pop(0)
            if self.turns and self.turns[0].get("role") == "assistant":
                self.turns.pop(0)

    def _history_char_len(self) -> int:
        return sum(len(t.get("content", "")) for t in self.turns)

    def history_for_prompt(
        self,
        user_text: str,
        policy: ContextPolicyName | ContextPolicy | None = None,
    ) -> list[dict]:
        if policy is None:
            policy = ContextPolicy.SHORT.value
        if isinstance(policy, ContextPolicy):
            policy = policy.value
        if is_ephemeral_user_query(user_text) or policy == ContextPolicy.STATELESS.value:
            return []
        rounds = policy_max_rounds(policy)
        cap = rounds * 2
        if cap <= 0:
            return []
        hard_cap = self.max_rounds * 2
        if hard_cap > 0:
            cap = min(cap, hard_cap)
        return list(self.turns[-cap:])

    def build_messages(
        self,
        system_prompt: str,
        user_text: str,
        policy: ContextPolicyName | ContextPolicy | None = None,
    ) -> list[dict]:
        if policy is None:
            policy = resolve_context_policy(user_text, route_cloud=False)
        messages = [{"role": "system", "content": system_prompt}]
        messages.extend(self.history_for_prompt(user_text, policy))
        messages.append({"role": "user", "content": (user_text or "").strip()})
        return messages


def make_conversation_context() -> ConversationContext:
    return ConversationContext()
