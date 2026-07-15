"""
pytest_runner.py
----------------
Runs pytest via subprocess and parses the JUnit XML output into a structured
dict.  Used for both the baseline run (original code) and the instrumented run.

Returns a dict with shape:
{
    "summary": { "passed": int, "failed": int, "errors": int,
                 "skipped": int, "total": int },
    "tests": [
        { "name": str, "status": "passed"|"failed"|"error"|"skipped",
          "file": str, "classname": str, "message": str|None,
          "duration": float }
    ]
}
"""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


# ── JUnit XML parser ──────────────────────────────────────────────────────────

def _parse_junit(xml_path: Path) -> dict:
    """Parse a JUnit XML file produced by --junit-xml into a structured dict."""
    tree = ET.parse(xml_path)
    root = tree.getroot()

    # pytest produces a <testsuites> or <testsuite> root
    if root.tag == "testsuites":
        suites = list(root)
    else:
        suites = [root]

    tests: list[dict] = []
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}

    for suite in suites:
        for tc in suite.iter("testcase"):
            name      = tc.get("name", "")
            classname = tc.get("classname", "")
            duration  = float(tc.get("time", 0))

            failure  = tc.find("failure")
            error    = tc.find("error")
            skipped  = tc.find("skipped")

            if error is not None:
                status  = "error"
                message = error.get("message") or error.text or ""
            elif failure is not None:
                status  = "failed"
                message = failure.get("message") or failure.text or ""
            elif skipped is not None:
                status  = "skipped"
                message = skipped.get("message") or ""
            else:
                status  = "passed"
                message = None

            counts[status] = counts.get(status, 0) + 1

            tests.append({
                "name":      name,
                "classname": classname,
                "status":    status,
                "message":   message,
                "duration":  duration,
            })

    summary = {
        "passed":  counts.get("passed",  0),
        "failed":  counts.get("failed",  0),
        "errors":  counts.get("error",   0),
        "skipped": counts.get("skipped", 0),
        "total":   len(tests),
    }
    return {"summary": summary, "tests": tests}


# ── Runner ────────────────────────────────────────────────────────────────────

def run_pytest(
    tests_dir:    Path,
    junit_xml:    Path,
    extra_env:    dict[str, str] | None = None,
    extra_args:   list[str]     | None  = None,
    plugin:       str           | None  = None,
    cwd:          Path          | None  = None,
    label:        str                   = "pytest",
) -> dict:
    """
    Run pytest on tests_dir, write JUnit XML to junit_xml, and return parsed
    results.

    Parameters
    ----------
    tests_dir  : Directory containing the test files.
    junit_xml  : Where to write --junit-xml output.
    extra_env  : Extra environment variables (e.g. {"PYTHONPATH": "..."}).
    extra_args : Extra pytest flags.
    plugin     : Optional pytest plugin module name passed via -p.
    cwd        : Working directory for subprocess (defaults to tests_dir.parent).
    label      : Label for console output.
    """
    junit_xml.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable, "-m", "pytest",
        str(tests_dir.absolute()),
        f"--junit-xml={junit_xml.absolute()}",
        "-q",
        "--tb=short",
        "--no-header",
    ]
    if plugin:
        cmd += ["-p", plugin]
    if extra_args:
        cmd += extra_args

    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    working_dir = str(cwd or tests_dir.parent)

    print(f"\n[pytest_runner] Running {label} ...")
    print(f"  cmd : {' '.join(cmd)}")
    if extra_env:
        for k, v in extra_env.items():
            print(f"  env : {k}={v}")

    result = subprocess.run(
        cmd,
        env=env,
        cwd=working_dir,
        capture_output=False,   # let output stream to console
    )

    print(f"[pytest_runner] exit code: {result.returncode}")

    if not junit_xml.exists():
        print(f"[pytest_runner] WARNING: no JUnit XML produced at {junit_xml}")
        return {
            "summary": {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "total": 0},
            "tests":   [],
        }

    parsed = _parse_junit(junit_xml)
    s = parsed["summary"]
    print(
        f"[pytest_runner] {label}: "
        f"{s['passed']} passed, {s['failed']} failed, "
        f"{s['errors']} errors, {s['skipped']} skipped  "
        f"(total {s['total']})"
    )
    return parsed
