#!/usr/bin/env python3
"""Run probes and print suggested perf_budget thresholds (p95 * headroom)."""
import json
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from perf_budget import PROBE_RUNS, REGRESSION_MAX_RATIO, STREAM_CASES, BASELINE_JSON
from perf_probe import load_engines, probe_stream_case, p95


def main():
    runs = int(os.environ.get("PERF_PROBE_RUNS", str(PROBE_RUNS)))
    baseline = {"device": "jetson-orin-nano-8gb", "runs": runs, "cases": {}}

    print("=== Local stack ===")
    load_engines(use_cloud=False, reuse=False)
    from perf_probe import _ENGINES
    lt = (_ENGINES or {}).get("local_tts")
    _, llm_l, tts_l = _ENGINES["asr"], _ENGINES["llm"], _ENGINES["tts"]

    for q, lim in STREAM_CASES.items():
        if lim.expected_route != "local":
            continue
        s = probe_stream_case(llm_l, tts_l, q, runs, local_tts=lt)
        row = {
            "ttft_p95": p95(s["first_tok"]),
            "ttfa_p95": p95(s["ttfa"]),
            "t_turn_p95": p95(s["total"]),
            "route": s["route"],
        }
        baseline["cases"][q] = row
        h = REGRESSION_MAX_RATIO
        print(
            f"  {q!r}: TTFT<={row['ttft_p95']*h:.2f} TTFA<={row['ttfa_p95']*h:.2f} "
            f"T_turn<={row['t_turn_p95']*h:.2f}"
        )

    print("=== Cloud LLM + local Kokoro ===")
    load_engines(use_cloud=True, reuse=False)
    from perf_probe import _ENGINES as E2
    lt2 = (E2 or {}).get("local_tts")
    _, llm_c, tts_c = E2["asr"], E2["llm"], E2["tts"]

    for q, lim in STREAM_CASES.items():
        if lim.expected_route != "cloud":
            continue
        s = probe_stream_case(llm_c, tts_c, q, runs, local_tts=lt2)
        row = {
            "ttft_p95": p95(s["first_tok"]),
            "ttfa_p95": p95(s["ttfa"]),
            "t_turn_p95": p95(s["total"]),
            "route": s["route"],
        }
        baseline["cases"][q] = row
        h = REGRESSION_MAX_RATIO
        print(
            f"  {q!r}: TTFT<={row['ttft_p95']*h:.2f} TTFA<={row['ttfa_p95']*h:.2f} "
            f"T_turn<={row['t_turn_p95']*h:.2f}"
        )

    with open(BASELINE_JSON, "w", encoding="utf-8") as f:
        json.dump(baseline, f, ensure_ascii=False, indent=2)
    print(f"Wrote {BASELINE_JSON}")


if __name__ == "__main__":
    main()
