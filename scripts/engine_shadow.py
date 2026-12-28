#!/usr/bin/env python3
"""Shadow measurement for the engine routes: Python oracle vs ``swarm._native``.

For each ``swarm/engine_select.py`` route this script runs a small
production-shaped workload on the route's Python oracle and, where a
``swarm._native`` export exists for that route, on the native export, and
records ``{route, equivalent, latency_python_ms, latency_native_ms,
divergence}`` into a JSON report (``--out``). Routes with no native export
(binary-only routes: the write gates, ``orch_plan``/``orch_assign``,
``orch_status`` transition/ingest and ``swarm_tool catalog``) are recorded
with ``equivalent=False`` and a ``no-native-export`` divergence; the script
never invents a native leg for them.

Measured routes (native leg in ``swarm/_native.pyi``):

- ``orch_status.read`` -- ``decode_reply_wire``. Workload: the ``errors``
  reply texts of ``crates/gsd-route/tests/vectors/pydumps.json`` (reused,
  not invented); Python oracle is ``json.loads`` of the same bytes.
- ``redact`` (``SWARM_REDACT_ENGINE``, not ``GSD_ENGINE``) --
  ``redact_spans``. Python oracle is ``swarm.redact.redact_spans`` with the
  engine unset (pure Python); the native leg is the same call with
  ``SWARM_REDACT_ENGINE=rust``. Workload: production-shaped secret-bearing
- ``orch_status.read`` -- ``decode_reply_wire``. Workload: the ``errors``
  reply texts of ``crates/gsd-route/tests/vectors/pydumps.json`` wrapped
  in the wire envelope ``{"exit_code", "stdout"}`` (reused, not invented);
  Python oracle is ``json.loads`` of the same bytes.

``run_both``/``measure`` are importable so tests can drive them with a
fixture native module; ``build_report`` assembles the report dict from
rows. This script measures and records only: it flips no default and
deletes no machinery.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
VECTORS = ROOT / "crates" / "gsd-route" / "tests" / "vectors" / "pydumps.json"

ROUTES: tuple[dict[str, Any], ...] = (
    {"route": "orch_status.read", "native_export": "decode_reply_wire", "workload": "pydumps-vectors"},
    {"route": "orch_status.transition", "native_export": None, "workload": "binary-only"},
    {"route": "orch_status.ingest", "native_export": None, "workload": "binary-only"},
    {"route": "qa_gate", "native_export": None, "workload": "binary-only"},
    {"route": "rel_plan", "native_export": None, "workload": "binary-only"},
    {"route": "rev_gate", "native_export": None, "workload": "binary-only"},
    {"route": "sec_gate", "native_export": None, "workload": "binary-only"},
    {"route": "orch_plan", "native_export": None, "workload": "binary-only"},
    {"route": "orch_assign", "native_export": None, "workload": "binary-only"},
    {"route": "swarm_tool.catalog", "native_export": None, "workload": "binary-only"},
    {"route": "redact", "native_export": "redact_spans", "workload": "secret-strings"},
)


def _divergence(kind: str, detail: str) -> dict[str, str]:
    return {"kind": kind, "detail": detail}


def measure(
    route: str,
    py_fn: Callable[[Any], Any],
    native_fn: Callable[[Any], Any] | None,
    cases: list[Any],
    *,
    repeats: int = 5,
) -> dict[str, Any]:
    """Run ``cases`` on both legs ``repeats`` times; return one report row.

    ``equivalent`` is True only when every case agrees on both legs.
    ``divergence`` is None when equivalent, else ``{kind, detail}`` with
    kind one of ``value-mismatch``, ``native-error``, ``native-missing``
    or ``no-native-export``.
    """
    row: dict[str, Any] = {
        "route": route,
        "native_export": None,
        "equivalent": False,
        "latency_python_ms": None,
        "latency_native_ms": None,
        "divergence": None,
        "cases": len(cases),
    }
    if native_fn is None:
        row["divergence"] = _divergence(
            "no-native-export",
            f"{route} has no swarm._native export; it runs on the gsd_engine binary or stays in Python",
        )
        return row

    def timed(fn: Callable[[Any], Any]) -> tuple[float, list[Any], Exception | None]:
        samples: list[float] = []
        outputs: list[Any] = []
        error: Exception | None = None

        def sample() -> float:
            nonlocal outputs
            start = time.perf_counter()
            outputs = [fn(case) for case in cases]
            return (time.perf_counter() - start) * 1000.0

        try:
            # extend keeps the samples taken before a failing repeat
            samples.extend(sample() for _ in range(max(1, repeats)))
        except Exception as exc:  # noqa: BLE001 - recorded, never raised
            error = exc
        return (statistics.median(samples) if samples else 0.0), outputs, error

    py_ms, py_out, py_err = timed(py_fn)
    if py_err is not None:
        row["divergence"] = _divergence("native-error", f"python oracle failed: {type(py_err).__name__}: {py_err}")
        return row
    row["latency_python_ms"] = round(py_ms, 4)
    nat_ms, nat_out, nat_err = timed(native_fn)
    if nat_err is not None:
        row["divergence"] = _divergence("native-error", f"native leg failed: {type(nat_err).__name__}: {nat_err}")
        return row
    row["latency_native_ms"] = round(nat_ms, 4)
    mismatch = next(
        (
            (index, expected, actual)
            for index, (expected, actual) in enumerate(zip(py_out, nat_out))
            if _normalize(expected) != _normalize(actual)
        ),
        None,
    )
    if mismatch is not None:
        index, expected, actual = mismatch
        row["divergence"] = _divergence(
            "value-mismatch", f"case {index}: python={_short(expected)} native={_short(actual)}"
        )
        return row
    row["equivalent"] = True
    return row


def _normalize(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [tuple(item) if isinstance(item, (list, tuple)) else item for item in value]
    return value


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 200 else text[:197] + "..."


def _load_pydumps_replies() -> list[bytes]:
    doc = json.loads(VECTORS.read_text(encoding="utf-8"))
    envelopes = [{"exit_code": 2, "stdout": case["reply"]} for case in doc["errors"]]
    return [json.dumps(envelope).encode("utf-8") for envelope in envelopes]


def _redact_cases() -> list[str]:
    ghp = "ghp_" + "a1B2c3D4" * 5
    sk = "sk-" + "Zx9Qw8Er7Ty6Ui5O"
    akia = "AKIA" + "ABCDEFGHIJ012345"
    jwt = "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "dBjftJeZ4PmB92K27uhbUJU1p1r"
    return [
        f"call failed with {ghp} again",
        f"Authorization: Bearer abcdefghij0123456789xyz and {sk}",
        f"aws key {akia} expires soon",
        f"token={jwt} in log line",
        "ordinary prose with no secrets at all here",
        f"mixed {ghp} then {akia} then plain text",
    ]


def run_both(*, repeats: int = 5, include: set[str] | None = None) -> dict[str, Any]:
    """Measure every route in ``ROUTES``; return the report dict."""
    sys.path.insert(0, str(ROOT))
    try:
        from swarm._native_loader import load_native  # noqa: WPS433

        native = load_native()
        native_available = True
    except Exception:  # noqa: BLE001 - recorded as native-missing, never raised
        native = None
        native_available = False

    def measured(spec: dict[str, Any]) -> dict[str, Any]:
        export = spec["native_export"]
        row = _measure_route(str(spec["route"]), export, native, repeats=repeats)
        row["native_export"] = export
        return row

    rows = [measured(spec) for spec in ROUTES if include is None or str(spec["route"]) in include]
    return build_report(rows, native_available=native_available)


def _measure_route(route: str, export: Any, native: Any, *, repeats: int) -> dict[str, Any]:
    native_fn = getattr(native, export, None) if native is not None and export else None
    if export is None:
        return measure(route, lambda case: case, None, [], repeats=repeats)
    if native_fn is None:
        row = measure(route, lambda case: case, None, [], repeats=repeats)
        row["divergence"] = _divergence(
            "native-missing", f"swarm._native.{export} unavailable (extension not built); route stays on Python"
        )
        return row
    if route == "orch_status.read":
        cases: list[Any] = _load_pydumps_replies()
        return measure(route, lambda data: json.loads(data), native_fn, cases, repeats=repeats)
    if route == "redact":
        from swarm import redact  # noqa: WPS433

        cases = _redact_cases()

        def py_leg(text: str) -> Any:
            os.environ.pop("SWARM_REDACT_ENGINE", None)
            return redact.redact_spans(text)

        def native_leg(text: str) -> Any:
            os.environ["SWARM_REDACT_ENGINE"] = "rust"
            return redact.redact_spans(text)

        try:
            return measure(route, py_leg, native_leg, cases, repeats=repeats)
        finally:
            os.environ.pop("SWARM_REDACT_ENGINE", None)
    return measure(route, lambda case: case, native_fn, [], repeats=repeats)


def build_report(rows: list[dict[str, Any]], *, native_available: bool) -> dict[str, Any]:
    """Assemble the report document from per-route ``measure`` rows."""
    return {
        "schema": "engine-shadow.v1",
        "native_available": native_available,
        "routes": rows,
        "summary": {
            "routes": len(rows),
            "equivalent": sum(1 for row in rows if row["equivalent"]),
            "no_native_export": sum(
                1 for row in rows if (row.get("divergence") or {}).get("kind") == "no-native-export"
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="write the JSON report here")
    parser.add_argument("--repeats", type=int, default=5, help="timing repeats per leg")
    parser.add_argument("--route", action="append", default=None, help="only this route (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="print a canned ok report and exit without measuring")
    parser.add_argument("--json", action="store_true", dest="json_output", help="emit the report as JSON")
    args = parser.parse_args(argv)
    if args.dry_run:
        report = {
            "agent": "A01",
            "script": "engine_shadow",
            "status": "ok",
            "dry_run": True,
            "routes": [route["route"] for route in ROUTES],
            "summary": "dry-run: engine_shadow would measure Python oracle vs swarm._native over the listed routes",
        }
        print(json.dumps(report))
        return 0
    if not args.out:
        parser.error("--out is required")
    report = run_both(repeats=args.repeats, include=set(args.route) if args.route else None)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    sys.stdout.writelines(
        f"{row['route']}: equivalent={row['equivalent']} "
        f"python_ms={row['latency_python_ms']} native_ms={row['latency_native_ms']} "
        f"divergence={(row['divergence'] or {}).get('kind', 'none')}\n"
        for row in report["routes"]
    )
    print(f"engine_shadow: wrote {args.out} ({report['summary']['routes']} routes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
