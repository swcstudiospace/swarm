#!/usr/bin/env python3
"""A11 — aggregate per-surface coverage reports against the floors in coverage-floors.json.

Surfaces (python, rust, ts) each point at a coverage report produced by their own
toolchain: coverage.py JSON (``totals.percent_covered``) for python, lcov
(``SF``/``LF``/``LH`` records, summed across files) for rust and ts. A surface whose
``baseline``/``floor`` is null is not-yet-baselined: its coverage is measured and
reported when a report exists, but no number is ever invented for it and it can
never fail the run. Missing or unparseable reports degrade to a
``skipped:tool-missing``-style note with ``coverage_pct: null``, never to fabricated
coverage. The run fails (status ``fail``, exit 1) only when a baselined surface —
one with a non-null floor — measures below that floor; otherwise the aggregate
status is ``ok-with-notes``.

Ratchet rule: floors only move up, with justifying tests, in the same PR as the
measurement that justifies the new floor. A floor is never lowered to make a
failing run pass, and a null floor is only replaced by a measured baseline in a
PR that includes the report (or the tests that regenerate it) proving it.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import AgentScript, Ctx  # noqa: E402

DEFAULT_CONFIG = "coverage-floors.json"


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_python_coverage(path: Path) -> float | None:
    """coverage.py JSON: ``totals.percent_covered``; None when absent or malformed."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pct = _number(data["totals"]["percent_covered"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return round(pct, 4) if pct is not None else None


def parse_lcov_coverage(path: Path) -> float | None:
    """lcov: ``100 * sum(LH) / sum(LF)`` over every record; None when no lines were found."""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    found = hit = 0
    for line in text.splitlines():
        key, sep, value = line.strip().partition(":")
        if not sep or key not in ("LF", "LH"):
            continue
        try:
            count = int(value)
        except ValueError:
            continue
        if key == "LF":
            found += count
        else:
            hit += count
    if found == 0:
        return None
    return round(100.0 * hit / found, 4)


def read_coverage(report_path: Path) -> float | None:
    if report_path.suffix == ".json":
        return parse_python_coverage(report_path)
    return parse_lcov_coverage(report_path)


def evaluate_surface(name: str, cfg: object, root: Path) -> tuple[dict[str, Any], str | None]:
    cfg = cfg if isinstance(cfg, dict) else {}
    floor = _number(cfg.get("floor"))
    report_rel = cfg.get("report") if isinstance(cfg.get("report"), str) and cfg.get("report") else None
    entry: dict[str, Any] = {"coverage_pct": None, "floor": floor, "status": "report-missing"}
    if report_rel is None:
        return entry, f"{name}: skipped:tool-missing — no coverage report configured"
    report_path = Path(report_rel)
    if not report_path.is_absolute():
        report_path = root / report_path
    if not report_path.is_file():
        return entry, f"{name}: skipped:tool-missing — coverage report not found: {report_rel}"
    pct = read_coverage(report_path)
    if pct is None:
        return entry, f"{name}: skipped:tool-missing — coverage report unparseable or empty: {report_rel}"
    entry["coverage_pct"] = pct
    if floor is None:
        entry["status"] = "not-yet-baselined"
        return entry, f"{name}: not-yet-baselined — measured {pct}% with a null floor; no floor invented"
    entry["status"] = "below-floor" if pct < floor else "ok"
    return entry, (f"{name}: below-floor — {pct}% < floor {floor}%" if entry["status"] == "below-floor" else None)


def evaluate(config: object, root: Path) -> dict[str, Any]:
    surfaces_cfg = config.get("surfaces") if isinstance(config, dict) else None
    surfaces: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    if not isinstance(surfaces_cfg, dict):
        notes.append("skipped:tool-missing — coverage-floors config has no surfaces mapping")
        surfaces_cfg = {}
    for name, cfg in surfaces_cfg.items():
        entry, note = evaluate_surface(str(name), cfg, root)
        surfaces[str(name)] = entry
        if note:
            notes.append(note)
    below = [name for name, e in surfaces.items() if e["status"] == "below-floor"]
    status = "fail" if below else "ok-with-notes"
    return {"status": status, "surfaces": surfaces, "notes": notes,
            "summary": f"coverage floors {status} — {len(surfaces)} surface(s)"
                       + (f"; below floor: {', '.join(below)}" if below else "")}


def load_config(root: Path, config_arg: str | None) -> tuple[dict[str, Any], list[str], Path]:
    path = Path(config_arg) if config_arg else root / DEFAULT_CONFIG
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        return {}, [f"skipped:tool-missing — coverage-floors config not found: {path.name}"], path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {}, [f"skipped:tool-missing — coverage-floors config unparseable: {type(e).__name__}"], path
    if not isinstance(data, dict):
        return {}, ["skipped:tool-missing — coverage-floors config is not a JSON object"], path
    return data, [], path


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    if ctx.dry_run:
        return {"status": "ok", "dry_run": True, "surfaces": {}, "notes": [],
                "summary": "dry-run: coverage floors not evaluated"}
    config, load_notes, config_path = load_config(ctx.root, getattr(args, "config", None))
    report = evaluate(config, ctx.root)
    report["notes"] = load_notes + report["notes"]
    report["config"] = str(config_path)
    return report


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="coverage floors config (default: coverage-floors.json under --root)")


if __name__ == "__main__":
    sys.exit(AgentScript("A11", "coverage_floors", run, description=__doc__, add_args=add_args).main())
