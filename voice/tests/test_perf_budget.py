#!/usr/bin/env python3
"""Stream latency and memory checks on a configured Jetson Orin Nano 8GB."""
import os
import sys
import time

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from cloud_services import cloud_ready, is_online
from perf_budget import (
    MEM_PEAK_GB,
    MEM_WARN_BASELINE_GB,
    PROBE_RUNS,
    STREAM_CASES,
    TTS_RTF_P95_LOCAL,
    TTS_RTF_SAMPLE,
)
from perf_probe import (
    check_baseline_regression,
    check_stream_limits,
    probe_stream_case,
    system_mem_gb,
)


pytestmark = pytest.mark.hardware


@pytest.fixture(scope="module")
def base_engines():
    """Single ASR+LLM+TTS load for whole session (avoid 7GB double resident)."""
    from pipeline import ASREngine, LLMEngine, TTSEngine

    la = ASREngine()
    ll = LLMEngine()
    lt = TTSEngine()
    import perf_probe
    perf_probe._ENGINES = {
        "key": "base",
        "asr": la,
        "llm": ll,
        "tts": lt,
        "local_tts": lt,
    }
    return la, ll, lt


@pytest.fixture(scope="module")
def local_stack(base_engines):
    return base_engines


@pytest.fixture(scope="module")
def cloud_stack(base_engines):
    from config import USE_CLOUD_WHEN_ONLINE
    if not USE_CLOUD_WHEN_ONLINE or not cloud_ready():
        pytest.skip("Cloud mode or credentials not configured")
    if not is_online():
        pytest.skip("network offline")
    from cloud_services import build_hybrid_stack

    la, ll, lt = base_engines
    return build_hybrid_stack(la, ll, lt)


def _warn_memory():
    import warnings
    used = system_mem_gb()
    if used > MEM_WARN_BASELINE_GB:
        warnings.warn(
            f"系统已用 {used:.2f}GB > {MEM_WARN_BASELINE_GB}GB，围栏结果可能受 open-webui 等影响",
            stacklevel=2,
        )


@pytest.mark.parametrize("query", [q for q, lim in STREAM_CASES.items() if lim.expected_route == "local"])
def test_local_stream_p95(local_stack, query):
    _warn_memory()
    llm, tts = local_stack[1], local_stack[2]
    from perf_probe import _ENGINES
    lt = (_ENGINES or {}).get("local_tts")
    runs = int(os.environ.get("PERF_PROBE_RUNS", str(PROBE_RUNS)))
    samples = probe_stream_case(llm, tts, query, runs, local_tts=lt)
    errs = check_stream_limits(query, samples, STREAM_CASES[query])
    errs.extend(check_baseline_regression(query, samples))
    assert not errs, "\n".join(errs)


@pytest.mark.parametrize("query", [q for q, lim in STREAM_CASES.items() if lim.expected_route == "cloud"])
def test_cloud_stream_p95(cloud_stack, query):
    _warn_memory()
    llm, tts = cloud_stack[1], cloud_stack[2]
    from perf_probe import _ENGINES
    lt = (_ENGINES or {}).get("local_tts")
    runs = int(os.environ.get("PERF_PROBE_RUNS", str(PROBE_RUNS)))
    samples = probe_stream_case(llm, tts, query, runs, local_tts=lt)
    errs = check_stream_limits(query, samples, STREAM_CASES[query])
    errs.extend(check_baseline_regression(query, samples))
    assert not errs, "\n".join(errs)


def test_00_memory_peak_after_local_load(local_stack):
    """Run before cloud_stack loads to avoid double-resident peak."""
    used = system_mem_gb()
    assert used <= MEM_PEAK_GB, f"Mem_peak={used:.2f}GB > {MEM_PEAK_GB}GB"


def test_kokoro_rtf_local(local_stack):
    tts = local_stack[2]
    text = TTS_RTF_SAMPLE
    t0 = time.time()
    path = "/tmp/perf_rtf.wav"
    out = tts.synthesize(text, path)
    elapsed = time.time() - t0
    assert out, "Kokoro synthesize failed"
    import soundfile as sf
    info = sf.info(out)
    dur = info.duration if info.duration > 0 else 0.5
    rtf = elapsed / dur
    assert rtf <= TTS_RTF_P95_LOCAL, f"RTF={rtf:.2f} > {TTS_RTF_P95_LOCAL}"
