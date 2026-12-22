"""mic_recovery.py — ReSpeaker 麦克风坏流检测（两种坏相）+ 共享阈值。

2026-06-15 真机确诊：ReSpeaker XVF3800 的 USB 等时输入流会周期性卡死，dmesg 刷
`tegra-xusb ... WARN: buffer overrun event for slot 5 ep 2`。坏流有两种相，阈值用
当天真实采样标定：
  (a) overrun 撕裂：流被撕碎——rms 很高、取值字母表极小(uniq 少)、大量精确零。
      真值样本 rms≈0.50  uniq≈166  zero≈0.22  phase2≈0.25。
  (b) 恒零死流：每第 3 个采样恒为 0。真值样本 rms≈0.02  uniq≈13  zero≈0.96  phase2≈1.0。
正常音频（安静房间）真值样本 rms≈0.007  uniq≈1853  zero≈0.007  phase2≈0.007。

根因在设备/USB 层（所在 Realtek hub 0bda:5489 的 ppps 为假、VBUS 不真断；叠加内核
5.15.148-tegra 缺 CVE-2024-26659 的 xHCI overrun 修复），软件复位救不回，唯一真解是
物理拔插 USB。本模块只负责"识别坏流"，由调用方做"止血 + 告警 + 等待恢复"。
"""
from __future__ import annotations

import numpy as np

# ---- 共享阈值（mic_health.py 与 wake_assistant.py 看门狗共用，杜绝阈值漂移）----
HEALTH_RMS_HOT = 0.20       # "高能量"门槛：正常安静房间 rms≈0.001-0.02，远低于此
HEALTH_UNIQ_MIN = 64        # 取值多样性：正常有上千，撕裂流极少
HEALTH_UNIQ_HARD = 8        # 极端小字母表（如恒零相的十几个值）
HEALTH_ZERO_HOT = 0.15      # 精确零占比：真实音频几乎为 0，撕裂流大量填零
HEALTH_PHASE2_ZERO = 0.90   # 坏相(b)：phase2(每第3采样)恒零
MIN_SAMPLES = 8000          # 少于 0.5s 不判（样本不足，避免误判）


def stream_metrics(ch0):
    """对单声道(ch0)样本算健康指标。接受 float32 归一化([-1,1)) 或 int16。返回 dict 或 None。"""
    a = np.asarray(ch0)
    if a.size == 0:
        return None
    if np.issubdtype(a.dtype, np.floating):
        i16 = np.clip(np.round(a * 32768.0), -32768, 32767).astype(np.int16)
        f = a.astype(np.float32)
    else:
        i16 = a.astype(np.int16)
        f = i16.astype(np.float32) / 32768.0
    n = int(i16.size)
    return {
        "rms": float(np.sqrt(np.mean(f * f))),
        "uniq": int(np.unique(i16).size),
        "zero_ratio": float(np.mean(i16 == 0)),
        "phase2_zero": float(np.mean(i16[2::3] == 0)) if n >= 3 else 0.0,
        "n": n,
    }


def is_bad_stream(m):
    """判断指标是否为坏流。返回 (bad: bool, why: str)。所有"撕裂"判据都带高能量前置，
    真实静音/语音/纯音都不命中（正常音频 uniq 多、精确零少）。"""
    if not m or m["n"] < MIN_SAMPLES:
        return False, "insufficient"
    if m["phase2_zero"] > HEALTH_PHASE2_ZERO:
        return True, "phase2-zero(死流)"
    if m["rms"] > HEALTH_RMS_HOT and m["uniq"] < HEALTH_UNIQ_MIN:
        return True, "overrun-tear(撕裂)"
    if m["uniq"] <= HEALTH_UNIQ_HARD and m["rms"] > 0.05:
        return True, "tiny-alphabet(撕裂)"
    if m["rms"] > HEALTH_RMS_HOT and m["zero_ratio"] > HEALTH_ZERO_HOT:
        return True, "hot-zeros(撕裂)"
    return False, "ok"


def assess(ch0):
    """一站式：算指标 + 判坏。返回 (bad: bool, why: str, metrics: dict)。"""
    m = stream_metrics(ch0)
    bad, why = is_bad_stream(m)
    return bad, why, (m or {})
