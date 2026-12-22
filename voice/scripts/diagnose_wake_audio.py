#!/usr/bin/env python3
"""
分环节诊断唤醒链路（离线真实录音，模拟 wake_assistant 主循环）。

用法:
  python3 scripts/diagnose_wake_audio.py /path/to/recording.m4a
  python3 scripts/diagnose_wake_audio.py /path/to/recording.m4a --channel 0

本地诊断样本示例
  cp sample.m4a test_audio/user_wake.m4a
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from wake_assistant import (  # noqa: E402
    ASR_MIN_RMS,
    BackgroundFastWake,
    MIC_CHANNELS,
    READ_MS,
    SEG_MIN_PEAK,
    StreamingVAD,
    USE_CHANNEL,
    WAKE_SCAN_HOP,
    WAKE_SCAN_MIN_PEAK,
    WAKE_SCAN_WIN,
    normalize_audio,
)
from wake_detect import build_wake_norm, match_wake  # noqa: E402
from pipeline import ASREngine  # noqa: E402


def load_audio(path: str, target_sr: int = 16000) -> tuple[np.ndarray, int, str]:
    """m4a/mp3/wav -> float32 mono @ 16k."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".wav",):
        import soundfile as sf
        s, sr = sf.read(path, dtype="float32", always_2d=True)
        mono = s.mean(axis=1) if s.ndim > 1 else s[:, 0]
    else:
        wav_tmp = "/tmp/diagnose_wake_conv.wav"
        cmd = [
            "ffmpeg", "-y", "-i", path,
            "-ac", "1", "-ar", str(target_sr),
            "-f", "wav", wav_tmp,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {r.stderr[-500:]}")
        import soundfile as sf
        mono, sr = sf.read(wav_tmp, dtype="float32")
        src = f"ffmpeg->{wav_tmp}"
    if sr != target_sr:
        n = int(round(len(mono) * target_sr / sr))
        mono = np.interp(
            np.linspace(0, len(mono), n, endpoint=False),
            np.arange(len(mono)), mono,
        ).astype(np.float32)
        sr = target_sr
    return np.ascontiguousarray(mono), sr, ext


def audio_stats(samples: np.ndarray, label: str):
    dur = len(samples) / 16000
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    rms = float(np.sqrt(np.mean(samples ** 2))) if len(samples) else 0.0
    print(f"  [{label}] dur={dur:.2f}s peak={peak:.4f} rms={rms:.4f}")
    return peak, rms


def asr_local(asr, seg: np.ndarray) -> str:
    st = asr.recognizer.create_stream()
    st.accept_waveform(16000, normalize_audio(seg))
    asr.recognizer.decode_stream(st)
    return asr._clean_text(st.result.text or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio", help="m4a/wav/mp3 录音路径")
    ap.add_argument("--channel", type=int, default=USE_CHANNEL, help="若源为双声道 reshape 时用")
    args = ap.parse_args()

    path = os.path.abspath(args.audio)
    if not os.path.isfile(path):
        print(f"FAIL: 文件不存在: {path}")
        print("请先把微信 m4a 拷到 Jetson，例如:")
        print("  test_audio/user_wake.m4a")
        sys.exit(1)

    print("=" * 64)
    print("唤醒链路分环节诊断（离线模拟真实主循环）")
    print(f"文件: {path}")
    print("=" * 64)

    print("\n[1] 解码 / 重采样 16kHz mono")
    try:
        mono, sr, ext = load_audio(path)
        print(f"  格式={ext} sr={sr} samples={len(mono)}")
    except Exception as e:
        print(f"  FAIL: {e}")
        sys.exit(1)
    peak, rms = audio_stats(mono, "整段")
    if peak < 0.01:
        print("  WARN: 峰值极低，可能静音或声道错误")

    print("\n[2] 加载 ASR + VAD（与 wake_assistant 相同参数）")
    asr = ASREngine()
    vad = StreamingVAD()
    wake_norm = build_wake_norm()
    fast = BackgroundFastWake(
        asr, wake_norm, WAKE_SCAN_WIN, WAKE_SCAN_HOP, WAKE_SCAN_MIN_PEAK
    )

    print("\n[3] 模拟麦克风 100ms 块 → VAD 切句（含周期性 flush，同 wake_assistant）")
    hop = int(16000 * READ_MS / 1000)
    segments = []
    chunk_peaks = []
    import time as _time
    from wake_assistant import VAD_FLUSH_INTERVAL
    last_flush = 0.0
    for i in range(0, len(mono), hop):
        chunk = mono[i : i + hop]
        if len(chunk) < hop // 2:
            break
        chunk_peaks.append(float(np.max(np.abs(chunk))))
        segments.extend(vad.feed(chunk))
        try:
            if vad.vad.is_speech_detected():
                now = _time.time()
                if now - last_flush >= VAD_FLUSH_INTERVAL:
                    segments.extend(vad.flush_pending())
                    last_flush = now
        except Exception:
            pass
        _time.sleep(READ_MS / 1000.0)
    segments.extend(vad.flush_pending())

    print(f"  共读取块数={len(chunk_peaks)} VAD 句段数={len(segments)}")
    if chunk_peaks:
        print(
            f"  块峰值: min={min(chunk_peaks):.4f} max={max(chunk_peaks):.4f} "
            f"mean={np.mean(chunk_peaks):.4f}"
        )
    if not segments:
        print("  FAIL: VAD 未切出任何句段 —— 唤醒不会触发（调低 VAD_THRESHOLD 或检查音量）")
    else:
        print("  OK: VAD 有输出")

    print("\n[4] 每句段 → 本地 ASR → 唤醒匹配（等同休眠态 VAD 路径）")
    any_wake = False
    for idx, seg in enumerate(segments, 1):
        seg_peak = float(np.max(np.abs(seg)))
        seg_rms = float(np.sqrt(np.mean(seg ** 2)))
        drop = []
        if seg_peak < SEG_MIN_PEAK:
            drop.append(f"peak<{SEG_MIN_PEAK}")
        if seg_rms < ASR_MIN_RMS:
            drop.append(f"rms<{ASR_MIN_RMS}")
        if drop:
            print(
                f"  #{idx} [{len(seg)/16000:.2f}s peak={seg_peak:.3f} rms={seg_rms:.4f}] "
                f"DROP ({', '.join(drop)})"
            )
            continue
        text = asr_local(asr, seg)
        woke = match_wake(text, wake_norm)
        flag = " *** WAKE ***" if woke else ""
        print(
            f"  #{idx} [{len(seg)/16000:.2f}s peak={seg_peak:.3f} rms={seg_rms:.4f}] "
            f"ASR={text!r}{flag}"
        )
        if woke:
            any_wake = True

    print("\n[5] 模拟后台快速唤醒（实时节奏喂块 + pop_hit）")
    fast.reset()
    fast_hits = []
    import time as _time
    for i in range(0, len(mono), hop):
        chunk = mono[i : i + hop]
        if len(chunk) < hop // 2:
            break
        fast.feed(chunk)
        _time.sleep(READ_MS / 1000.0)
        hit = fast.pop_hit()
        if hit:
            fast_hits.append((i / 16000, hit))
    _time.sleep(WAKE_SCAN_HOP + 0.1)
    hit = fast.pop_hit()
    if hit:
        fast_hits.append((len(mono) / 16000, hit))
    fast.stop()
    if fast_hits:
        for t, hit in fast_hits:
            print(f"  t={t:.2f}s 快速唤醒命中: {hit!r}")
        any_wake = True
    else:
        print("  快速唤醒: 无命中")

    print("\n[6] 整段滚动窗 ASR（不分 VAD，排查是否被切句截断）")
    win = int(16000 * WAKE_SCAN_WIN)
    hop_s = WAKE_SCAN_HOP
    t = 0.0
    while t * 16000 < len(mono):
        start = int(t * 16000)
        buf = mono[max(0, start - win) : start + win]
        if len(buf) >= int(16000 * 0.35) and float(np.max(np.abs(buf))) >= WAKE_SCAN_MIN_PEAK:
            text = asr_local(asr, buf)
            if match_wake(text, wake_norm):
                print(f"  t={t:.2f}s 滚动窗命中: {text!r}")
                any_wake = True
        t += hop_s

    print("\n" + "=" * 64)
    if any_wake:
        print("结论: PASS — 录音中可识别唤醒词，问题可能在麦克风采集/服务占用/播放回声")
        print("建议: systemctl --user stop xiaole 后 python3 wake_debug.py 15 对比现场麦")
    else:
        print("结论: FAIL — 该录音在当前参数下无法唤醒")
        print("建议: 调低 SEG_MIN_PEAK/VAD_THRESHOLD，或扩充 wake_detect 近音词")
    print("=" * 64)
    sys.exit(0 if any_wake else 1)


if __name__ == "__main__":
    main()
