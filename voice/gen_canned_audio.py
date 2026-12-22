#!/usr/bin/env python3
"""
One-time / maintenance: synthesize fixed phrases with MiMo (cloud) into assets/canned/.
用 MiMo 云端自然声预生成固定短句（唤醒/休眠/提示等），零延迟即时播放，彻底取代 espeak。
Run: ./venv/bin/python3 gen_canned_audio.py
"""
import hashlib
import json
import os
import re
import sys

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from cloud_services import MimoTTSClient, is_online, mimo_ready
from canned_audio import DEFAULT_DIR, _norm_key

# All fixed spoken lines (must match wake_assistant.py lists + handle fallbacks)
CANNED_PHRASES = [
    # wake（自然口语，随机播）
    "哎，在呢",
    "嗯，我在",
    "诶，怎么啦",
    "在的，你说",
    # sleep
    "好嘞",
    "那我先歇着了",
    "随时叫我",
    "拜拜～",
    # idle timeout
    "没声了，我先休息一下",
    "好像没人说话，睡了啊",
    "那我歇会儿",
    # rare fallbacks
    "没听清，再说一遍？",
    "嗯……我没太明白",
    "这个我不太确定",
]


def slug(text: str) -> str:
    """Unique filename per exact phrase (norm collision would overwrite wav)."""
    key = _norm_key(text) or "empty"
    safe = re.sub(r"[^\w一-鿿]+", "_", key)[:24].strip("_") or "phrase"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{safe}_{digest}"


def main():
    out_dir = DEFAULT_DIR
    os.makedirs(out_dir, exist_ok=True)
    print(f"[gen] output -> {out_dir}")
    if not mimo_ready():
        print("[gen] ERROR: 未配置 MiMo 密钥 (.env)")
        sys.exit(1)
    if not is_online():
        print("[gen] ERROR: 当前离线，无法用 MiMo 生成；联网后重试")
        sys.exit(1)
    tts = MimoTTSClient()

    manifest: dict[str, str] = {}
    for text in CANNED_PHRASES:
        fname = f"{slug(text)}.wav"
        path = os.path.join(out_dir, fname)
        print(f"[gen] {text!r} -> {fname}")
        try:
            result = tts.synthesize(text, path)
        except Exception as e:
            print(f"[gen] FAIL: {text!r}: {e}")
            sys.exit(1)
        if not result or not os.path.isfile(path):
            print(f"[gen] FAIL: {text!r}")
            sys.exit(1)
        manifest[text] = fname

    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f"[gen] done {len(manifest)} clips (MiMo 自然声)")


if __name__ == "__main__":
    main()
