#!/usr/bin/env python3
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wake_detect import match_wake, build_wake_norm


def test_wake_exact():
    wn = build_wake_norm()
    assert match_wake("小乐", wn)
    assert match_wake("你好小乐", wn)
    assert match_wake("小乐你好", wn)


def test_wake_homophone():
    wn = build_wake_norm()
    assert match_wake("佳乐", wn)
    assert match_wake("晓乐同学", wn)
    assert match_wake("小勒你好", wn)


def test_wake_negative():
    wn = build_wake_norm()
    assert not match_wake("快乐", wn)
    assert not match_wake("音乐很好听", wn)
    assert not match_wake("嗯", wn)
    assert not match_wake("", wn)
