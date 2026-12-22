#!/usr/bin/env python3
"""Shared LLM stream clause splitting for bench and wake_assistant."""
from __future__ import annotations

import re
from typing import Optional

try:
    from config import CLAUSE_COMMA_MIN, CLAUSE_FORCE_LEN, CLAUSE_FORCE_LEN_FIRST
except ImportError:
    CLAUSE_COMMA_MIN = 8
    CLAUSE_FORCE_LEN = 20
    CLAUSE_FORCE_LEN_FIRST = 16


def clause_cut(buf: str, *, is_first: bool = False) -> Optional[int]:
    """Return cut index in buf, or None if not enough text yet."""
    if not buf:
        return None
    m = re.search(r"[。！？!?\n]", buf)
    if m:
        return m.end()
    comma_min = max(4, CLAUSE_COMMA_MIN - 2) if is_first else CLAUSE_COMMA_MIN
    force_len = CLAUSE_FORCE_LEN_FIRST if is_first else CLAUSE_FORCE_LEN
    mc = re.search(r"[，、,；;]", buf)
    if mc and mc.end() >= comma_min:
        return mc.end()
    if len(buf) >= force_len:
        return len(buf)
    return None


def iter_clauses_from_stream(pieces):
    """Yield (segment, is_first_clause) from an iterable of LLM token chunks."""
    buf = ""
    is_first = True
    for piece in pieces:
        if not piece:
            continue
        buf += piece
        while True:
            cut = clause_cut(buf, is_first=is_first)
            if cut is None:
                break
            seg = buf[:cut].strip()
            buf = buf[cut:]
            if seg:
                yield seg, is_first
                is_first = False
    rem = buf.strip()
    if rem:
        yield rem, is_first
