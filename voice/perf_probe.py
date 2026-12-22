#!/usr/bin/env python3
"""Shared performance probes for bench, pytest, and calibrate_perf."""
from __future__ import annotations

import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from streaming_utils import iter_clauses_from_stream  # noqa: E402

_ENGINES: dict[str, Any] | None = None


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    sorted_v = sorted(values)
    idx = max(0, int(round(0.95 * (len(sorted_v) - 1))))
    return sorted_v[idx]


def load_engines(*, use_cloud: bool = True, reuse: bool = True):
    global _ENGINES
    key = "cloud" if use_cloud else "local"
    if reuse and _ENGINES and _ENGINES.get("key") == key:
        return _ENGINES["asr"], _ENGINES["llm"], _ENGINES["tts"]
    from pipeline import ASREngine, LLMEngine, TTSEngine
    from cloud_services import build_hybrid_stack

    la = ASREngine()
    ll = LLMEngine()
    lt = TTSEngine()
    if use_cloud:
        asr, llm, tts = build_hybrid_stack(la, ll, lt, use_cloud=True)
    else:
        asr, llm, tts = la, ll, lt
    _ENGINES = {"key": key, "asr": asr, "llm": llm, "tts": lt, "local_tts": lt}
    return asr, llm, tts


def _resolve_tts(tts, local_tts=None):
    """Use local Kokoro for local-route probes unless production cloud probe."""
    eng = _ENGINES or {}
    local = local_tts or eng.get("local_tts")
    if os.environ.get("PERF_PRODUCTION_TTS", "").strip() in ("1", "true", "yes"):
        return tts
    if os.environ.get("PERF_FORCE_LOCAL_TTS", "").strip() in ("1", "true", "yes"):
        return local or tts
    return local or tts


def synthesize_clause(tts, text: str, path: str, clause_index: int = 0) -> str:
    return tts.synthesize(text, path) or ""


def run_stream_turn(
    llm,
    tts,
    query: str,
    *,
    local_tts=None,
    production_tts: bool = False,
) -> dict[str, Any]:
    if production_tts:
        os.environ["PERF_PRODUCTION_TTS"] = "1"
    synth_tts = _resolve_tts(tts, local_tts)
    ex = ThreadPoolExecutor(max_workers=4)
    t0 = time.time()
    first_tok = None
    futs = []
    idx = 0

    def _synth(seg: str, i: int):
        p = f"/tmp/perf_clause_{i}.wav"
        synthesize_clause(synth_tts, seg, p, i)
        return time.time() - t0

    try:
        for seg, _is_first in iter_clauses_from_stream(llm.chat_stream(query)):
            if first_tok is None:
                first_tok = time.time() - t0
            futs.append(ex.submit(_synth, seg, idx))
            idx += 1
    finally:
        ex.shutdown(wait=True)
    comps = [f.result() for f in futs]
    route = getattr(llm, "last_route", "local")
    if route == "deepseek":
        route_key = "cloud"
    else:
        route_key = "local"
    ttfa = comps[0] if comps else 0.0
    total = max(comps) if comps else 0.0
    return {
        "first_tok": first_tok or 0.0,
        "ttfa": ttfa,
        "total": total,
        "clauses": len(futs),
        "route": route_key,
    }


def probe_stream_case(
    llm,
    tts,
    query: str,
    runs: int,
    *,
    local_tts=None,
    production_tts: bool = False,
) -> dict[str, list[float]]:
    rows = [
        run_stream_turn(
            llm, tts, query, local_tts=local_tts, production_tts=production_tts,
        )
        for _ in range(runs)
    ]
    return {
        "first_tok": [r["first_tok"] for r in rows],
        "ttfa": [r["ttfa"] for r in rows],
        "total": [r["total"] for r in rows],
        "route": rows[-1]["route"] if rows else "local",
    }


def check_stream_limits(query: str, samples: dict[str, list[float]], limits) -> list[str]:
    errs = []
    ft = p95(samples["first_tok"])
    ta = p95(samples["ttfa"])
    tot = p95(samples["total"])
    if ft > limits.ttft_p95:
        errs.append(f"case={query!r} metric=TTFT p95={ft:.2f}s limit={limits.ttft_p95}s")
    if ta > limits.ttfa_p95:
        errs.append(f"case={query!r} metric=TTFA p95={ta:.2f}s limit={limits.ttfa_p95}s")
    if tot > limits.t_turn_p95:
        errs.append(f"case={query!r} metric=T_turn p95={tot:.2f}s limit={limits.t_turn_p95}s")
    exp = limits.expected_route
    got = samples.get("route", "local")
    if got != exp:
        errs.append(f"case={query!r} metric=route got={got} expected={exp}")
    return errs


def system_mem_gb() -> float:
    import psutil
    return psutil.virtual_memory().used / 1024 ** 3


def check_baseline_regression(
    query: str,
    samples: dict[str, list[float]],
    *,
    baseline_path: str | None = None,
    max_ratio: float | None = None,
) -> list[str]:
    """Fail if current p95 exceeds baseline.json by more than max_ratio (default 1.15)."""
    import json
    from perf_budget import BASELINE_JSON, REGRESSION_MAX_RATIO

    path = baseline_path or BASELINE_JSON
    ratio = max_ratio if max_ratio is not None else REGRESSION_MAX_RATIO
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    base = (data.get("cases") or {}).get(query)
    if not base:
        return []
    errs = []
    for metric, sample_key, base_key in (
        ("TTFT", "first_tok", "ttft_p95"),
        ("TTFA", "ttfa", "ttfa_p95"),
        ("T_turn", "total", "t_turn_p95"),
    ):
        b = float(base.get(base_key, 0) or 0)
        cur = p95(samples[sample_key])
        cap = b * ratio
        if b > 0 and cur > cap:
            errs.append(
                f"case={query!r} metric={metric} p95={cur:.2f}s > baseline*{ratio}={cap:.2f}s"
            )
    return errs
