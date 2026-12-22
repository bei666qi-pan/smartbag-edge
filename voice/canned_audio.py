#!/usr/bin/env python3
"""Pre-generated Kokoro WAV clips for fixed short phrases (zero synth latency)."""
import json
import os
import re

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(PROJECT_ROOT, "assets", "canned")


def _norm_key(text: str) -> str:
    return re.sub(r"[\s,，。、!！?？.~…:：;；\"'`～]+", "", text or "")


class CannedAudio:
    def __init__(self, root: str = DEFAULT_DIR):
        self.root = root
        self.by_text: dict[str, str] = {}
        self.by_norm: dict[str, str] = {}
        manifest = os.path.join(root, "manifest.json")
        if os.path.isfile(manifest):
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
            for text, rel in data.items():
                path = rel if os.path.isabs(rel) else os.path.join(root, rel)
                if os.path.isfile(path):
                    self.by_text[text] = path
                    self.by_norm[_norm_key(text)] = path

    def path_for(self, text: str) -> str | None:
        if not text:
            return None
        if text in self.by_text:
            return self.by_text[text]
        return self.by_norm.get(_norm_key(text))

    def has(self, text: str) -> bool:
        return self.path_for(text) is not None

    def count(self) -> int:
        return len(self.by_text)
