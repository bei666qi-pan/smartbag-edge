#!/usr/bin/env python3
"""One-shot wake debug: record -> VAD segments -> ASR -> wake match."""
import os
import re
import sys
import time

import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from pipeline import ASREngine
from wake_assistant import (
    ASR_MIN_RMS,
    StreamingVAD,
    norm_text,
    normalize_audio,
    open_mic,
    read_mono,
    MIC_CHANNELS,
    READ_MS,
    USE_CHANNEL,
)
from wake_detect import WAKE_WORDS, build_wake_norm, match_wake
from audio_utils import find_audio_devices


def main():
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    mic_dev, _ = find_audio_devices()
    print(f"mic={mic_dev} ch={USE_CHANNEL} ASR_MIN_RMS={ASR_MIN_RMS}")
    print(f"wake_norm sample: {[norm_text(w) for w in WAKE_WORDS[:4]]}...")
    print(f"\n>>> 请对着麦克风说 {seconds} 秒（建议：小乐、小乐你好）\n")

    asr = ASREngine()
    vad = StreamingVAD()
    mic = open_mic(mic_dev)
    read_bytes = int(16000 * READ_MS / 1000) * MIC_CHANNELS * 2
    wake_norm = build_wake_norm()
    t_end = time.time() + seconds
    seg_n = 0

    while time.time() < t_end:
        mono = read_mono(mic, read_bytes)
        if mono is None:
            print("[mic] stream ended")
            break
        for seg in vad.feed(mono):
            rms = float(np.sqrt(np.mean(seg ** 2)))
            seg_n += 1
            if rms < ASR_MIN_RMS:
                print(f"  #{seg_n} [{len(seg)/16000:.1f}s rms={rms:.4f}] DROP (below ASR_MIN_RMS)")
                continue
            st = asr.recognizer.create_stream()
            st.accept_waveform(16000, normalize_audio(seg))
            asr.recognizer.decode_stream(st)
            text = asr._clean_text(st.result.text or "")
            nt = norm_text(text)
            woke = match_wake(text, wake_norm)
            flag = " *** WAKE HIT ***" if woke else ""
            print(f"  #{seg_n} [{len(seg)/16000:.1f}s rms={rms:.4f}] ASR={text!r} norm={nt!r}{flag}")

    mic.terminate()
    print(f"\n>>> done segments={seg_n}")


if __name__ == "__main__":
    main()
