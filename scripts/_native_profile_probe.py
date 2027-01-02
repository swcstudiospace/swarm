#!/usr/bin/env python3
"""Measure the built ``swarm._native`` extension: artifact profile/size, import and call latency.

Usage: python3 scripts/_native_profile_probe.py [--json]

Print JSON with path, bytes, profile, debug_info, import_ms and call_ms. A release wheel must report
profile=release (no DWARF sections, < 30 MiB); the local default remains the debug build until the
wheel-release evidence is accepted (U19 HITL-12 careful mode).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from itertools import repeat
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm import _native_loader  # noqa: E402
from swarm.continuum import kernel  # noqa: E402


def _fresh_import_ms() -> float:
    """Time importing `swarm._native` in a fresh interpreter (excluding interpreter startup)."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import time; t=time.perf_counter(); import swarm._native; print((time.perf_counter()-t)*1000.0)",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return -1.0
    try:
        return round(float(proc.stdout.strip().splitlines()[-1]), 3)
    except (ValueError, IndexError):
        return -1.0


def measure(iterations: int = 1000) -> dict[str, object]:
    import_ms = _fresh_import_ms()
    module = _native_loader.load_native()
    report = _native_loader.native_build_report(module)
    call_name = next((name for name in ("graph_api_version", "wire_codes", "version") if hasattr(module, name)), None)
    calls = 0
    call_ms = 0.0
    if call_name is not None:
        fn = getattr(module, call_name)
        fn()  # warm one call outside the timing loop
        start = time.perf_counter()
        # The continuum kernel drives fn() iterations times; the timed region stays inside this call.
        kernel.each_star(fn, repeat((), iterations))
        call_ms = (time.perf_counter() - start) * 1000.0
        calls = max(iterations, 0)
    report.update(
        {
            "import_ms": round(import_ms, 3),
            "call_name": call_name,
            "calls": calls,
            "call_ms": round(call_ms, 3),
            "call_us_each": round(1000.0 * call_ms / calls, 3) if calls else None,
        }
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--iterations", type=int, default=1000)
    args = parser.parse_args(argv)
    report = measure(max(1, args.iterations))
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(
            f"native profile={report['profile']} bytes={report['bytes']} "
            f"import_ms={report['import_ms']} call={report['call_name']} us_each={report['call_us_each']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
