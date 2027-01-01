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
import os
import sys
import time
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


def _lcov_count(line: str) -> tuple[str, int] | None:
    """``("LF" | "LH", count)`` for a well-formed line-total record, else None."""
    key, sep, value = line.strip().partition(":")
    if not sep or key not in ("LF", "LH"):
        return None
    try:
        return key, int(value)
    except ValueError:
        return None


def parse_lcov_coverage(path: Path) -> float | None:
    """lcov: ``100 * sum(LH) / sum(LF)`` over every record; None when no lines were found."""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    counts = list(filter(None, map(_lcov_count, text.splitlines())))
    found = sum(count for key, count in counts if key == "LF")
    hit = sum(count for key, count in counts if key == "LH")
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
    notes: list[str] = []
    if not isinstance(surfaces_cfg, dict):
        notes.append("skipped:tool-missing — coverage-floors config has no surfaces mapping")
        surfaces_cfg = {}
    evaluated = [(str(name), *evaluate_surface(str(name), cfg, root)) for name, cfg in surfaces_cfg.items()]
    surfaces = {name: entry for name, entry, _ in evaluated}
    notes.extend(note for _, _, note in evaluated if note)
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


def _resolve(root: Path, value: str | None) -> Path | None:
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else root / path


def _floor_value(cfg: object) -> float | None:
    return _number(cfg.get("floor")) if isinstance(cfg, dict) else None


def _surfaces_cfg(config: object) -> dict[str, Any]:
    surfaces = config.get("surfaces") if isinstance(config, dict) else None
    return surfaces if isinstance(surfaces, dict) else {}


def _load_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"file not found: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"unparseable JSON ({type(exc).__name__}): {path}"
    if not isinstance(data, dict):
        return None, f"not a JSON object: {path}"
    return data, None


def _decision_covers(decision: dict[str, Any], surface: str, old_floor: float | None, new_floor: float | None) -> bool:
    approved = decision.get("approved_by")
    reason = decision.get("reason")
    if not isinstance(approved, str) or not approved.strip():
        return False
    if not isinstance(reason, str) or not reason.strip():
        return False
    entries = decision.get("surfaces")
    if not isinstance(entries, dict):
        return False
    entry = entries.get(surface)
    if not isinstance(entry, dict):
        return False
    if _number(entry.get("from")) != old_floor:
        return False
    return _number(entry.get("to")) == new_floor


def ratchet_violations(current: object, candidate: object, decision_path: Path | None) -> list[str]:
    """Return floor-ratchet violations for a candidate coverage-floors config.

    Raising a floor or leaving it unchanged is allowed. Arming a null floor (owner sign-off required) or
    lowering/clearing a non-null floor requires an approved decision record matching the surface and from/to values.
    """
    decision: dict[str, Any] | None = None
    decision_problem: str | None = None
    if decision_path is not None:
        decision, decision_problem = _load_json_object(decision_path)
        if decision is not None and decision.get("schema") not in (None, "coverage-floor-decision/v1"):
            decision_problem = f"unsupported decision schema: {decision.get('schema')!r}"
            decision = None
    current_surfaces = _surfaces_cfg(current)
    candidate_surfaces = _surfaces_cfg(candidate)
    floors = (
        (name, _floor_value(current_surfaces.get(name)), _floor_value(candidate_surfaces.get(name)))
        for name in sorted(set(current_surfaces) | set(candidate_surfaces))
    )
    violations = [
        f"{name}: floor change {old_floor!r} -> {new_floor!r} requires an approved coverage-floor-decision/v1 record"
        for name, old_floor, new_floor in floors
        if old_floor != new_floor
        # raise is allowed without a decision
        and not (old_floor is not None and new_floor is not None and new_floor > old_floor)
        and (decision is None or decision_problem is not None or not _decision_covers(decision, name, old_floor, new_floor))
    ]
    if decision_path is not None and decision is None and not violations:
        violations.append(decision_problem or f"invalid ratchet decision record: {decision_path}")
    return violations


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def baseline_report(config: object, report: dict[str, Any], config_path: Path) -> dict[str, Any]:
    config_surfaces = _surfaces_cfg(config)
    measured = report.get("surfaces") if isinstance(report.get("surfaces"), dict) else {}

    def baseline_entry(name: str, cfg: Any) -> dict[str, Any]:
        entry = measured.get(name) if isinstance(measured.get(name), dict) else {}
        cfg_dict = cfg if isinstance(cfg, dict) else {}
        return {
            "baseline": _number(cfg_dict.get("baseline")),
            "floor": _floor_value(cfg_dict),
            "measured": entry.get("coverage_pct"),
            "status": entry.get("status"),
            "report": cfg_dict.get("report"),
        }

    surfaces = {str(name): baseline_entry(name, cfg) for name, cfg in config_surfaces.items()}
    # measured surfaces the config does not name; update() inserts pair by pair, so the membership test sees earlier ones
    surfaces.update(
        (str(name), {
            "baseline": None,
            "floor": entry.get("floor"),
            "measured": entry.get("coverage_pct"),
            "status": entry.get("status"),
            "report": None,
        })
        for name, entry in measured.items()
        if name not in surfaces and isinstance(entry, dict)
    )
    return {
        "schema": "coverage-baseline/v1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "report_only": True,
        "config": str(config_path),
        "floors_armed": any(_floor_value(cfg) is not None for cfg in config_surfaces.values()),
        "surfaces": surfaces,
        "notes": list(report.get("notes") or []),
    }


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    if ctx.dry_run:
        return {"status": "ok", "dry_run": True, "surfaces": {}, "notes": [],
                "summary": "dry-run: coverage floors not evaluated"}
    candidate_arg = getattr(args, "check_ratchet", None)
    if candidate_arg:
        current, current_notes, _ = load_config(ctx.root, getattr(args, "config", None))
        candidate_path = _resolve(ctx.root, candidate_arg)
        candidate, candidate_error = _load_json_object(candidate_path) if candidate_path else (None, "no candidate path")
        notes = list(current_notes)
        if candidate is None:
            return {"status": "fail", "ratchet_violations": [], "notes": notes + [candidate_error or "candidate unreadable"],
                    "summary": "coverage floor ratchet check fail — candidate unreadable"}
        decision_path = _resolve(ctx.root, getattr(args, "ratchet_decision", None))
        violations = ratchet_violations(current, candidate, decision_path)
        status = "fail" if violations else "ok"
        notes.extend(f"ratchet-violation: {violation}" for violation in violations)
        return {"status": status, "ratchet_violations": violations, "notes": notes,
                "summary": f"coverage floor ratchet check {status} — {len(violations)} violation(s)"}
    config, load_notes, config_path = load_config(ctx.root, getattr(args, "config", None))
    report = evaluate(config, ctx.root)
    report["notes"] = load_notes + report["notes"]
    report["config"] = str(config_path)
    report_only = bool(getattr(args, "report_only", False))
    if report_only:
        below = [name for name, entry in report["surfaces"].items() if entry.get("status") == "below-floor"]
        if below:
            report["notes"].append(f"report-only: below-floor ignored for {', '.join(below)}")
        report["status"] = "ok-with-notes"
        report["summary"] = f"coverage floors report-only — {len(report['surfaces'])} surface(s) measured, no enforcement"
        report["report_only"] = True
    baseline_arg = getattr(args, "baseline_report", None)
    if baseline_arg:
        baseline_path = _resolve(ctx.root, baseline_arg)
        if baseline_path is None:
            report["notes"].append("skipped:tool-missing — baseline report path empty")
        else:
            payload = baseline_report(config, report, config_path)
            _write_json_atomic(baseline_path, payload)
            report["baseline_report"] = str(baseline_path)
            report["notes"].append(f"baseline-report written: {baseline_path} (floors unchanged; report-only)")
    return report


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="coverage floors config (default: coverage-floors.json under --root)")
    p.add_argument("--report-only", action="store_true", help="measure and report without failing on below-floor surfaces")
    p.add_argument("--baseline-report", metavar="PATH", help="write a report-only coverage-baseline/v1 JSON snapshot")
    p.add_argument("--check-ratchet", metavar="CANDIDATE", help="check a candidate coverage-floors JSON against the ratchet policy")
    p.add_argument("--ratchet-decision", metavar="PATH", help="approved coverage-floor-decision/v1 record permitting a floor lowering/arming")


if __name__ == "__main__":
    sys.exit(AgentScript("A11", "coverage_floors", run, description=__doc__, add_args=add_args).main())
