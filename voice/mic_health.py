#!/usr/bin/env python3
"""麦克风健康检查：exit 0=正常/可用，exit 1=卡死（phase2 恒为 0 的坏模式）。
若设备被占用导致录音失败，视为"未知"→ exit 0（让启动继续，别阻塞服务）。
"""
import sys, subprocess, re
import numpy as np
import soundfile as sf

out = subprocess.run(["arecord", "-l"], capture_output=True, text=True).stdout
m = re.search(r"card (\d+):.*Array", out)
card = m.group(1) if m else "0"
f = "/tmp/_mic_health.wav"

ret = subprocess.run(
    ["arecord", "-D", f"hw:{card},0", "-f", "S16_LE", "-r", "16000", "-c", "2", "-d", "2", f],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
)

if ret.returncode != 0:
    # 录音失败（设备忙或不存在）→ 让启动继续
    sys.exit(0)

try:
    import mic_recovery as mr           # 两种坏相统一判据（与运行期看门狗同套阈值，避免漂移）
    x, _ = sf.read(f, dtype="int16", always_2d=True)
    bad, why, m = mr.assess(x[:, 0])
    if bad:
        print(f"[mic_health] 坏流({why}) {m}", file=sys.stderr)
    sys.exit(1 if bad else 0)
except Exception:
    sys.exit(0)  # 读取/导入异常也视为可用，让启动继续
