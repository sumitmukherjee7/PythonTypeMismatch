"""
pipeline.py
-----------
Orchestrator for the library-scale type mismatch detection pipeline.

Steps
-----
  ① Static analysis         → logs/static_annotations.json
  ② Baseline pytest run     → logs/baseline_results.xml + .json
  ③ AST Instrumentation     → _instrumented/<pkg>/
  ④ Instrumented pytest run → logs/instrumented_results.xml + runtime_log.json
  ⑤ Test comparison         → logs/test_comparison.json
  ⑥ Annotation comparison   → logs/annotation_comparison.json

Usage
-----
  python -m library_checker.pipeline                      # uses defaults
  python -m library_checker.pipeline --help

Defaults (relative to the TypeMismatch repo root)
  --library   target/packaging/src/packaging
  --tests     target/packaging/tests
  --output    logs/
  --instrumented  _instrumented/packaging
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Make sure library_checker is importable when run as __main__
HERE = Path(__file__).parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from library_checker import (          # noqa: E402
    annotation_comparator,
    instrumenter,
    pytest_runner,
    static_analyser,
    test_comparator,
)


# ── Defaults ──────────────────────────────────────────────────────────────────

_DEFAULT_LIBRARY      = ROOT / "target" / "semver" / "src" / "semver"
_DEFAULT_TESTS        = ROOT / "target" / "semver" / "tests"
_DEFAULT_OUTPUT       = ROOT / "logs"
_DEFAULT_INSTRUMENTED = ROOT / "_instrumented" / "semver"


# ── Pipeline ──────────────────────────────────────────────────────────────────

def run_pipeline(
    library_dir:           Path,
    tests_dir:             Path,
    output_dir:            Path,
    instrumented_dir:      Path,
    extra_pytest_args:     list[str] | None = None,
    baseline_pytest_args:  list[str] | None = None,
    extra_pythonpath:      list[str] | None = None,
    baseline_extra_env:    dict[str, str] | None = None,
) -> None:
    import shutil
    output_dir.mkdir(parents=True, exist_ok=True)

    # Wipe the entire _instrumented/ parent to prevent stale packages
    # from a previous run from polluting PYTHONPATH (e.g. old `packaging`
    # lingering while we run `semver` tests).
    instrumented_parent = instrumented_dir.parent
    if instrumented_parent.exists():
        shutil.rmtree(instrumented_parent)
        print(f"  [pipeline] Cleared stale instrumented dir: {instrumented_parent}")
    instrumented_parent.mkdir(parents=True, exist_ok=True)

    # ── ① Static analysis ─────────────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("STEP 1 -- Static annotation extraction")
    print("=" * 70)
    static_log_path = output_dir / "static_annotations.json"
    static_entries  = static_analyser.analyse_library(library_dir)
    static_analyser.write_log(static_entries, static_log_path, library_dir.name)
    static_log      = json.loads(static_log_path.read_text(encoding="utf-8"))

    # ── ② Baseline pytest run ─────────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("STEP 2 -- Baseline pytest run (original code)")
    print("=" * 70)
    baseline_xml  = output_dir / "baseline_results.xml"
    baseline_json = output_dir / "baseline_results.json"
    # baseline_pytest_args defaults to extra_pytest_args if not specified separately.
    # Callers that need --override-ini=pythonpath= for the instrumented run (to suppress
    # a library's own pythonpath ini key) should pass baseline_pytest_args WITHOUT that
    # flag, otherwise the baseline run can't import the target library.
    _baseline_args = baseline_pytest_args if baseline_pytest_args is not None else extra_pytest_args
    baseline      = pytest_runner.run_pytest(
        tests_dir  = tests_dir,
        junit_xml  = baseline_xml,
        label      = "baseline",
        cwd        = tests_dir.parent,
        extra_args = _baseline_args,
        extra_env  = baseline_extra_env,
    )
    baseline_json.write_text(json.dumps(baseline, indent=2), encoding="utf-8")

    # ── ③ AST Instrumentation ─────────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("STEP 3 -- AST Instrumentation  (A -> A')")
    print("=" * 70)
    instrumenter.instrument_library(library_dir, instrumented_dir)

    # ── ④ Instrumented pytest run ─────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("STEP 4 -- Instrumented pytest run")
    print("=" * 70)
    runtime_log_path   = output_dir / "runtime_log.jsonl"
    if runtime_log_path.exists():
        runtime_log_path.unlink()
    instrumented_xml   = output_dir / "instrumented_results.xml"
    instrumented_json  = output_dir / "instrumented_results.json"

    # PYTHONPATH must include:
    #   • instrumented_dir.parent  so `import <pkg>` picks up A'
    #   • ROOT                     so `library_checker.probe_plugin` is importable
    #   • any extra paths (e.g. semver src/ for its conftest deps)
    extra_parts = os.pathsep.join(extra_pythonpath or [])
    pythonpath = os.pathsep.join(filter(None, [
        str(instrumented_dir.parent.absolute()),
        str(ROOT),
        extra_parts,
        os.environ.get("PYTHONPATH", ""),
    ]))

    if tests_dir.is_relative_to(library_dir):
        instrumented_tests_dir = instrumented_dir / tests_dir.relative_to(library_dir)
    else:
        instrumented_tests_dir = tests_dir

    hidden_library_dir = library_dir.parent / (library_dir.name + ".hidden_for_instrumentation")
    try:
        if library_dir.exists():
            library_dir.rename(hidden_library_dir)
            
        if tests_dir.parent.is_relative_to(library_dir):
            instrumented_cwd = instrumented_dir / tests_dir.parent.relative_to(library_dir)
        else:
            instrumented_cwd = tests_dir.parent

        instrumented_results = pytest_runner.run_pytest(
            tests_dir  = instrumented_tests_dir,
            junit_xml  = instrumented_xml,
            extra_env  = {
                "PYTHONPATH":     pythonpath,
                "PROBE_LOG_PATH": str(runtime_log_path.absolute()),
            },
            extra_args = extra_pytest_args,
            plugin     = "library_checker.probe_plugin",
            label      = "instrumented",
            cwd        = instrumented_cwd,
        )
    finally:
        if hidden_library_dir.exists():
            hidden_library_dir.rename(library_dir)
    instrumented_json.write_text(json.dumps(instrumented_results, indent=2), encoding="utf-8")

    # ── ⑤ Test comparison ─────────────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("STEP 5 -- Test result comparison")
    print("=" * 70)
    test_report = test_comparator.compare(baseline, instrumented_results)
    test_comparator.write_report(test_report, output_dir / "test_comparison.json")

    # ── ⑥ Annotation comparison ───────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("STEP 6 -- Static vs runtime annotation comparison")
    print("=" * 70)
    if runtime_log_path.exists():
        lines = runtime_log_path.read_text(encoding="utf-8").strip().split("\n")
        
        # Group entries by sig_key to restore the single-entry-per-type format
        # that the in-memory _annotations dict used to provide.
        grouped_annotations = {}
        for line in lines:
            if not line:
                continue
            e = json.loads(line)
            sig_key = (e.get("file"), e.get("line"), e.get("function_name"), e.get("parameter_name"), e.get("actual_type"))
            if sig_key not in grouped_annotations:
                grouped_annotations[sig_key] = e
                grouped_annotations[sig_key]["tests"] = set(e.get("tests", []))
            else:
                grouped_annotations[sig_key]["tests"].update(e.get("tests", []))
                
        # Convert sets back to lists
        annotations = []
        for e in grouped_annotations.values():
            e["tests"] = sorted(list(e["tests"]))
            annotations.append(e)
            
        runtime_log = {"annotations": annotations, "total_entries": len(annotations)}
        
        ann_report  = annotation_comparator.compare(static_log, runtime_log)
        annotation_comparator.write_report(ann_report, output_dir / "annotation_comparison.json")
    else:
        print("  [WARNING] No runtime log found — skipping annotation comparison.")
        print(f"  Expected: {runtime_log_path}")

    # ── Summary ───────────────────────────────────────────────────────────────
    print("\n" + "=" * 70)
    print("PIPELINE COMPLETE")
    print("=" * 70)
    print(f"  Logs directory : {output_dir}")
    for f in sorted(output_dir.glob("*.json")):
        size = f.stat().st_size
        print(f"    {f.name:<40s}  {size:>8,} bytes")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Library-scale type mismatch detection pipeline."
    )
    parser.add_argument("--library",      default=str(_DEFAULT_LIBRARY),      help="Path to library source directory")
    parser.add_argument("--tests",        default=str(_DEFAULT_TESTS),        help="Path to library test directory")
    parser.add_argument("--output",       default=str(_DEFAULT_OUTPUT),       help="Output log directory")
    parser.add_argument("--instrumented", default=str(_DEFAULT_INSTRUMENTED), help="Where to write instrumented code")
    parser.add_argument("--pytest-arg",   dest="pytest_args", action="append", default=[],
                        help="Extra pytest argument applied to BOTH baseline and instrumented runs (can be repeated).")
    parser.add_argument("--baseline-pytest-arg", dest="baseline_pytest_args", action="append", default=None,
                        help="Extra pytest argument applied to BASELINE run only (can be repeated). "
                             "If not set, --pytest-arg values are used for baseline too.")
    parser.add_argument("--extra-path",   dest="extra_paths", action="append", default=[],
                        help="Extra PYTHONPATH entries for instrumented run (can be repeated).")
    parser.add_argument("--baseline-path", dest="baseline_paths", action="append", default=[],
                        help="Extra PYTHONPATH entries for baseline run (can be repeated).")
    args = parser.parse_args()

    # Build baseline env if extra baseline paths were given
    baseline_env: dict[str, str] | None = None
    if args.baseline_paths:
        extra = os.pathsep.join(args.baseline_paths)
        baseline_env = {"PYTHONPATH": os.pathsep.join(filter(None, [extra, os.environ.get("PYTHONPATH", "")]))}

    run_pipeline(
        library_dir          = Path(args.library),
        tests_dir            = Path(args.tests),
        output_dir           = Path(args.output),
        instrumented_dir     = Path(args.instrumented),
        extra_pytest_args    = args.pytest_args or None,
        baseline_pytest_args = args.baseline_pytest_args,
        extra_pythonpath     = args.extra_paths or None,
        baseline_extra_env   = baseline_env,
    )


if __name__ == "__main__":
    main()


