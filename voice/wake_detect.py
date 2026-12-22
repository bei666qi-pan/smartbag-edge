#!/usr/bin/env python3
"""Wake-word matching helpers (shared by wake_assistant and tests)."""
from __future__ import annotations

import re
from typing import Iterable

# Keep in sync with wake_assistant.WAKE_WORDS / _WAKE_FUZZY_RE
WAKE_WORDS = [
    "小乐", "晓乐", "小勒", "小热", "小叶", "笑乐", "校乐",
    "肖乐", "效乐", "小乐乐", "你好小乐", "小乐你好", "小乐同学",
    "小得你好", "小德你好", "小勒你好",
    "佳乐", "嘉乐", "加乐", "佳乐你好", "嘉乐你好",
    "小了", "小呢", "小啦", "月乐", "消乐", "响乐", "享乐",
    "恩乐", "嗯乐", "儿乐",
]

WAKE_FUZZY_RE = re.compile(
    r"[小晓笑校肖效佳嘉加宵销霄消响享]乐|"
    r"小[得德勒热叶啦呢了]|"
    r"月乐|"
    r"[小晓笑佳嘉加消响].{0,2}你好|你好.{0,2}乐"
)


def norm_text(t: str) -> str:
    return re.sub(r"[\s,，。、!！?？.~…:：;；\"'`～]+", "", t or "")


def build_wake_norm(words: Iterable[str] | None = None) -> list[str]:
    return [norm_text(w) for w in (words or WAKE_WORDS)]


def match_wake(text: str, wake_norm: list[str] | None = None) -> bool:
    nt = norm_text(text)
    if not nt:
        return False
    wn = wake_norm or build_wake_norm()
    if any(w in nt for w in wn):
        return True
    return bool(WAKE_FUZZY_RE.search(nt))
