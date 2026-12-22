#!/usr/bin/env python3
"""
Kokoro 试听脚本：停 xiaole 后运行，合成测试句并 aplay 播放。
用法:
  ./venv/bin/python3 kokoro_preview.py              # 默认 KOKORO_SID
  ./venv/bin/python3 kokoro_preview.py 3 5 7      # 试听多个 sid
  ./venv/bin/python3 kokoro_preview.py --speed 0.95
"""
import argparse
import os
import subprocess
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from config import KOKORO_DIR, KOKORO_MODEL, KOKORO_SID, KOKORO_SPEED, TTS_PEAK_NORM
from audio_utils import find_audio_devices
from pipeline import TTSEngine

TEST_TEXT = "你好，我是小乐，现在我说话清楚多了吧，有什么需要随时叫我。"


def preview_sids(sids, speed: float, speaker: str):
    import numpy as np
    import soundfile as sf
    import sherpa_onnx

    d = os.path.join(PROJECT_ROOT, KOKORO_DIR)
    model_path = os.path.join(d, KOKORO_MODEL)
    if not os.path.isfile(model_path):
        alt = os.path.join(d, "model.onnx")
        model_path = alt if os.path.isfile(alt) else model_path
    lex_us = os.path.join(d, "lexicon-us-en.txt")
    lex_zh = os.path.join(d, "lexicon-zh.txt")
    lexicon = f"{lex_us},{lex_zh}" if os.path.isfile(lex_us) and os.path.isfile(lex_zh) else ""

    c = sherpa_onnx.OfflineTtsConfig()
    c.model.kokoro.model = model_path
    c.model.kokoro.voices = os.path.join(d, "voices.bin")
    c.model.kokoro.tokens = os.path.join(d, "tokens.txt")
    c.model.kokoro.data_dir = os.path.join(d, "espeak-ng-data")
    dict_dir = os.path.join(d, "dict")
    if os.path.isdir(dict_dir):
        c.model.kokoro.dict_dir = dict_dir
    if lexicon:
        c.model.kokoro.lexicon = lexicon
    c.model.num_threads = 4
    c.model.provider = "cpu"
    tts = sherpa_onnx.OfflineTts(c)

    for sid in sids:
        print(f"\n>>> sid={sid} speed={speed}")
        t0 = time.time()
        audio = tts.generate(TEST_TEXT, sid=sid, speed=speed)
        elapsed = time.time() - t0
        dur = len(audio.samples) / max(audio.sample_rate, 1)
        rtf = elapsed / max(dur, 1e-6)
        print(f"    合成 {elapsed:.2f}s  音频 {dur:.2f}s  RTF={rtf:.2f}")

        samples = np.array(audio.samples, dtype=np.float32)
        peak = float(np.max(np.abs(samples)))
        if peak > 1e-6 and peak < TTS_PEAK_NORM:
            samples = samples * (TTS_PEAK_NORM / peak)
        out = f"/tmp/kokoro_preview_sid{sid}.wav"
        sf.write(out, samples, audio.sample_rate)
        subprocess.run(["aplay", "-D", speaker, "-q", out], check=False)
        ans = input("    清晰自然？(y=选这个 / n=下一个 / q=退出): ").strip().lower()
        if ans == "y":
            print(f"\n✅ 推荐 sid={sid}")
            return sid
        if ans == "q":
            break
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sids", nargs="*", type=int, default=[KOKORO_SID])
    ap.add_argument("--speed", type=float, default=KOKORO_SPEED)
    args = ap.parse_args()

    if not os.path.isdir(os.path.join(PROJECT_ROOT, KOKORO_DIR)):
        print(f"模型目录不存在: {KOKORO_DIR}，请先完成下载解压")
        sys.exit(1)

    _, speaker = find_audio_devices()
    print(f"扬声器: {speaker}")
    print(f"测试句: {TEST_TEXT}\n")

    subprocess.run(["free", "-h"], check=False)
    chosen = preview_sids(args.sids, args.speed, speaker)
    if chosen is not None:
        print(f"\n请在 config.py 设置: KOKORO_SID = {chosen}")
    else:
        print("\n未选定音色；可再试: python3 kokoro_preview.py 3 4 5 7 9")


if __name__ == "__main__":
    main()
