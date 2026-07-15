"""
probe_plugin.py
---------------
A pytest plugin (loaded via -p library_checker.probe_plugin) that dumps the
accumulated _probe_registry annotations to a JSON file after the test session
completes.

How it works
------------
When the instrumented package is imported during the test run, each call to
_probe() inside the library accumulates into _probe_registry._annotations.
The pytest_sessionfinish hook fires once all tests are done, triggering the
dump.

This plugin must be loaded AFTER the instrumented package directory is on
sys.path (i.e. PYTHONPATH must be set before pytest starts).
"""

from __future__ import annotations

import os
from pathlib import Path


# ── Hooks ──────────────────────────────────────────────────────────────────────

def pytest_runtest_setup(item) -> None:
    try:
        import _probe_registry
        _probe_registry.current_test = item.nodeid
    except ImportError:
        pass

def pytest_runtest_teardown(item, nextitem) -> None:
    try:
        import _probe_registry
        _probe_registry.current_test = None
    except ImportError:
        pass

def pytest_sessionfinish(session, exitstatus) -> None:  # noqa: ANN001
    """
    Called by pytest after all tests have run.
    Imports _probe_registry (available because _instrumented/ is on sys.path)
    and dumps the annotation log.
    """
    try:
        import _probe_registry  # available via PYTHONPATH=_instrumented/  # noqa: PLC0415
    except ImportError:
        print("\n[probe_plugin] WARNING: _probe_registry not found on sys.path — no probe log written.")
        return

    # Output path: read from env var or default to logs/runtime_log.json
    out_path = os.environ.get(
        "PROBE_LOG_PATH",
        str(Path(__file__).parent.parent / "logs" / "runtime_log.json"),
    )
    _probe_registry.dump(out_path)
