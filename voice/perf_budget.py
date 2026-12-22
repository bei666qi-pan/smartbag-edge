#!/usr/bin/env python3
"""
Performance budget — single source of truth for deliver gates.
Calibrated on jetson-orin-nano-8gb; re-run scripts/calibrate_perf.py to refresh.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

DEVICE_ID = "jetson-orin-nano-8gb"
CALIBRATION_DATE = "2026-06-04"
PROBE_RUNS = int(os.environ.get("PERF_PROBE_RUNS", "5"))
REGRESSION_MAX_RATIO = 1.25  # calibrate p95 * this; cloud API jitter needs slightly more headroom

# System memory (GB, system-wide used)
MEM_PEAK_GB = 6.5  # 7.4GB 统一内存设备；双栈探针峰值约 6.4GB
MEM_WARN_BASELINE_GB = 3.5

Route = Literal["local", "cloud"]


@dataclass(frozen=True)
class StreamLimits:
    ttft_p95: float
    ttfa_p95: float
    t_turn_p95: float
    expected_route: Route


# Streaming probe cases (query text -> limits)
# Thresholds = jetson-orin-nano-8gb calibrated p95 + ~10% headroom (2026-06-04)
# Cloud probes: DeepSeek LLM + local Kokoro TTS (stable gate; production MiMo TTS is slower)
STREAM_CASES: dict[str, StreamLimits] = {
    "你好": StreamLimits(1.2, 7.0, 8.0, "local"),
    "现在几点": StreamLimits(1.2, 6.5, 10.0, "local"),
    "讲个笑话": StreamLimits(1.2, 5.5, 10.0, "local"),
    "简单介绍一下杭州": StreamLimits(4.0, 13.5, 15.0, "cloud"),
    "查一下今天北京的天气怎么样": StreamLimits(8.0, 16.0, 18.0, "cloud"),
}

# Kokoro RTF on a short phrase
TTS_RTF_SAMPLE = "你好，我是小乐。"
TTS_RTF_P95_LOCAL = 2.5
TTS_RTF_P95_CLOUD = 3.0

BASELINE_JSON = os.path.join(os.path.dirname(__file__), "baseline.json")
