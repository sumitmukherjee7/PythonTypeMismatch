"""
test_comparator.py
------------------
Compares baseline pytest results with instrumented pytest results to check
whether code instrumentation changed any test outcomes.

Statuses
--------
  STABLE_PASS       passed in both runs         (expected)
  STABLE_FAIL       failed/errored in both      (pre-existing failure, not our fault)
  REGRESSION        passed baseline → failed instrumented  ← BAD
  IMPROVEMENT       failed baseline → passed instrumented  (unexpected, log it)
  BASELINE_ONLY     test only in baseline run
  INSTRUMENTED_ONLY test only in instrumented run
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


# ── Status helpers ────────────────────────────────────────────────────────────

def _passing(status: str) -> bool:
    return status in ("passed", "skipped")


def _failing(status: str) -> bool:
    return status in ("failed", "error")


# ── Core comparison ───────────────────────────────────────────────────────────

def compare(baseline: dict, instrumented: dict) -> dict:
    """
    Match tests by (classname, name) and compute the comparison status.

    Parameters
    ----------
    baseline      : dict returned by pytest_runner.run_pytest()
    instrumented  : dict returned by pytest_runner.run_pytest()

    Returns a report dict.
    """

    def _key(t: dict) -> str:
        parts = t['classname'].split('.')
        suffix = '.'.join(parts[-2:]) if len(parts) > 1 else t['classname']
        return f"{suffix}::{t['name']}"

    base_idx  = {_key(t): t for t in baseline.get("tests",     [])}
    inst_idx  = {_key(t): t for t in instrumented.get("tests", [])}
    all_keys  = sorted(set(base_idx) | set(inst_idx))

    entries: list[dict] = []
    counts = {
        "STABLE_PASS":       0,
        "STABLE_FAIL":       0,
        "REGRESSION":        0,
        "IMPROVEMENT":       0,
        "BASELINE_ONLY":     0,
        "INSTRUMENTED_ONLY": 0,
    }

    for key in all_keys:
        in_base = key in base_idx
        in_inst = key in inst_idx

        base_t  = base_idx.get(key, {})
        inst_t  = inst_idx.get(key, {})

        base_status = base_t.get("status", "N/A")
        inst_status = inst_t.get("status", "N/A")

        if in_base and in_inst:
            if _passing(base_status) and _passing(inst_status):
                verdict = "STABLE_PASS"
            elif _failing(base_status) and _failing(inst_status):
                verdict = "STABLE_FAIL"
            elif _passing(base_status) and _failing(inst_status):
                verdict = "REGRESSION"
            elif _failing(base_status) and _passing(inst_status):
                verdict = "IMPROVEMENT"
            else:
                verdict = "STABLE_PASS"  # e.g. both skipped
        elif in_base:
            verdict = "BASELINE_ONLY"
        else:
            verdict = "INSTRUMENTED_ONLY"

        counts[verdict] += 1
        entries.append({
            "test_id":             key,
            "verdict":             verdict,
            "baseline_status":     base_status  if in_base else "N/A",
            "instrumented_status": inst_status  if in_inst else "N/A",
            "baseline_message":    base_t.get("message")  or "",
            "instrumented_message":inst_t.get("message")  or "",
        })

    # Sort: REGRESSION first (most important)
    priority = {
        "REGRESSION": 0, "IMPROVEMENT": 1, "STABLE_FAIL": 2,
        "BASELINE_ONLY": 3, "INSTRUMENTED_ONLY": 4, "STABLE_PASS": 5,
    }
    entries.sort(key=lambda e: (priority[e["verdict"]], e["test_id"]))

    return {
        "metadata": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "tool":         "test_comparator.py",
            "total_tests":  len(entries),
            "summary":      counts,
        },
        "comparisons": entries,
    }


# ── Writer ────────────────────────────────────────────────────────────────────

def write_report(report: dict, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    s = report["metadata"]["summary"]
    print(f"\n[test_comparator] Report -> {out_path}")
    print(f"  STABLE_PASS       : {s['STABLE_PASS']}")
    print(f"  STABLE_FAIL       : {s['STABLE_FAIL']}")
    print(f"  REGRESSION        : {s['REGRESSION']}  <-- must be 0")
    print(f"  IMPROVEMENT       : {s['IMPROVEMENT']}")
    print(f"  BASELINE_ONLY     : {s['BASELINE_ONLY']}")
    print(f"  INSTRUMENTED_ONLY : {s['INSTRUMENTED_ONLY']}")

    regressions = [e for e in report["comparisons"] if e["verdict"] == "REGRESSION"]
    if regressions:
        print("\n  !! REGRESSIONS (instrumentation changed behaviour) !!")
        for r in regressions:
            print(f"  {r['test_id']}")
            print(f"    instrumented error: {r['instrumented_message'][:120]}")
    else:
        print("\n  [OK] No regressions — instrumentation is transparent.")
