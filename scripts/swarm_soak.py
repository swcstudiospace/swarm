#!/usr/bin/env python3
"""A05 — Phase 9 soak: repeat the Phase 8 self-hosting flow and check end invariants per iteration.

  python3 scripts/swarm_soak.py [--iterations N] [--seconds S] [--out PATH] [--json]
  python3 scripts/swarm_soak.py --seconds 7200   # nightly shape (2h, CI-nightly, not per-PR)

Each iteration runs scripts/swarm_selfhost.py as a subprocess with --json (isolation: its own
fresh SWARM_DIR via tempfile.mkdtemp passed as --swarm-dir, its own throwaway signing key, and
a per-iteration correlation id), so no iteration can see another's Task Store. After each
iteration the invariants below are read back from that iteration's evidence and fresh store:

  (i)   no leaked leases: no non-terminal task (state outside DONE/CANCELLED/ESCALATED) still
        holding a lease mirror in notes.lease (a mirror whose state is not a settled state:
        released/completed/denied/refused/unleased/off/lost);
  (ii)  no orphaned worktrees: entries in the Phase 4 worktree registry
        (swarm.worktree_reaper.REGISTRY_FILENAME under the fresh SWARM_DIR) whose registry
        state is not "done". No registry file (the dry-run self-hosting flow registers no
        worktrees) means zero registrations left open. When the iteration's evidence carries
        a refusal, this invariant is report-only: the open entries are listed but do not
        fail the soak;
  (iii) verdict counts reconcile: recorded gate verdict rows on the correlation's tasks ==
        the rows the gate tasks that reached IN_REVIEW should have recorded (one row per
        gate_for target per IN_REVIEW attempt, attempts counted from attempt-history
        transitions), and the distinct gate_task issuers in the signed envelopes are exactly
        those gate tasks.

Evidence: {"iterations": [{"correlation_id", "tasks_done", "invariants": {...}}, ...],
"status": ...}. Exit 0 (AgentScript status "ok") only when every requested iteration ran,
every task is DONE, and every enforced invariant holds; a --seconds cap that stops the soak
before the requested iterations, or cuts an iteration short, is a fail, never a pass.

The AgentScript --dry-run flag is the usual canned contract: it reports the iterations and
invariant fields that would be checked and creates nothing (the real work already uses
swarm_run's own --dry-run via swarm_selfhost.py, so no live agent runs).
"""
from __future__ import annotations
import argparse
import json
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.script_base import ROOT, AgentScript, Ctx  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402
from swarm.worktree_reaper import REGISTRY_FILENAME  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

# Mirrors scripts/swarm_selfhost.py's defaults; forwarded to it per iteration.
DEFAULT_BRIEF = (
    "Self-hosting acceptance: verify correlation ids propagate through a swarm dry-run end to end "
    "(Phase 6 evidence)"
)
_TERMINAL_STATES = frozenset({"DONE", "CANCELLED", "ESCALATED"})
_SETTLED_LEASE_STATES = frozenset({"released", "completed", "denied", "refused", "unleased", "off", "lost"})


def _parse_json(text: str) -> dict[str, Any] | None:
    try:
        data: Any = json.loads(text)
    except ValueError:
        return None
    return cast(dict[str, Any], data) if isinstance(data, dict) else None


def _excerpt(text: str, returncode: int | None) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:500] if lines else f"exit {returncode} with no output"


def _is_holding(lease: Any) -> bool:
    """True when a notes.lease mirror still holds: present and not in a settled state."""
    if not isinstance(lease, dict) or not lease:
        return False
    state = lease.get("state")
    return state is None or str(state).lower() not in _SETTLED_LEASE_STATES


def _worktree_invariant(swarm_dir_path: Path, report_only: bool) -> dict[str, Any]:
    registry = swarm_dir_path / REGISTRY_FILENAME
    entries: list[dict[str, Any]] = []
    if registry.exists():
        doc = _parse_json(registry.read_text(encoding="utf-8", errors="replace"))
        if doc is not None and isinstance(doc.get("worktrees"), list):
            entries = [e for e in doc["worktrees"] if isinstance(e, dict)]
    open_entries = [{"path": str(e.get("path") or ""), "state": str(e.get("state") or "")}
                    for e in entries if str(e.get("state") or "") != "done"]
    return {"ok": not open_entries or report_only, "report_only": bool(report_only and open_entries),
            "registry_present": registry.exists(), "registered": len(entries),
            "open": open_entries, "open_count": len(open_entries)}


def _gate_task(envelope_json: str) -> str | None:
    """The gate task that issued a signed verdict envelope, if it names one."""
    env = _parse_json(envelope_json)
    payload: Any = env.get("payload") if env is not None else None
    gate_task: Any = payload.get("gate_task") if isinstance(payload, dict) else None
    return gate_task if isinstance(gate_task, str) and gate_task else None


def _invariants(swarm_dir_path: Path, correlation_id: str,
                evidence: dict[str, Any]) -> tuple[dict[str, Any], int, int]:
    """End invariants from one iteration's fresh store; returns (invariants, tasks_done, tasks_total)."""
    raw_blocked: Any = evidence.get("blocked_reasons")
    blocked: list[Any] = raw_blocked if isinstance(raw_blocked, list) else []
    report_only = "refus" in " ".join(str(b) for b in blocked).lower()
    raw_tasks: Any = evidence.get("tasks")
    evidence_tasks: list[Any] = raw_tasks if isinstance(raw_tasks, list) else []
    tasks_done = sum(1 for t in evidence_tasks if isinstance(t, dict) and t.get("state") == "DONE")
    tasks_total = len(evidence_tasks)
    leases: dict[str, Any] = {"ok": False, "leaked": [], "leaked_count": 0, "checked_tasks": 0}
    verdicts: dict[str, Any] = {"ok": False, "recorded_rows": 0, "expected_rows": 0,
                                "gate_tasks_in_review": [], "gate_task_attempts": 0, "issuers": []}
    db = swarm_dir_path / "tasks.db"
    if db.exists():
        store = TaskStore(db, read_only=True)
        try:
            rows = store.list(correlation_id=correlation_id)
            if rows:
                tasks_done = sum(1 for r in rows if r["state"] == "DONE")
                tasks_total = len(rows)
            leaked = [{"task_id": r["task_id"], "state": r["state"],
                       "lease_state": str((r.get("notes_json") or {}).get("lease", {}).get("state") or "")}
                      for r in rows
                      if r["state"] not in _TERMINAL_STATES and _is_holding((r.get("notes_json") or {}).get("lease"))]
            leases = {"ok": not leaked, "leaked": leaked, "leaked_count": len(leaked),
                      "checked_tasks": len(rows)}
            task_ids = [r["task_id"] for r in rows]
            recorded = 0
            issuers: set[str] = set()
            if task_ids:
                marks = ",".join("?" for _ in task_ids)
                count_row = store.conn.execute(
                    f"SELECT COUNT(*) FROM verdicts WHERE task_id IN ({marks})", task_ids).fetchone()
                recorded = int(count_row[0]) if count_row is not None else 0

                issuers.update(
                    gate_task for verdict_row in store.conn.execute(
                        f"SELECT envelope_json FROM verdicts WHERE task_id IN ({marks})", task_ids)
                    if (gate_task := _gate_task(str(verdict_row[0] or "")))
                )
            # (task id, IN_REVIEW attempts, gate_for targets) of every gate task that reached IN_REVIEW
            reviewed: list[tuple[str, int, int]] = [
                (row["task_id"], attempts, len(gate_for) if isinstance(gate_for := notes.get("gate_for"), list) else 0)
                for row in rows
                if (notes := row.get("notes_json") or {}).get("gate")
                and (attempts := sum(1 for h in store.history(row["task_id"]) if h.get("to_state") == "IN_REVIEW"))
            ]
            expected_rows = sum(tries * targets for _, tries, targets in reviewed)
            expected_issuers = {task_id for task_id, _, targets in reviewed if targets}
            verdicts = {"ok": recorded == expected_rows and issuers == expected_issuers,
                        "recorded_rows": recorded, "expected_rows": expected_rows,
                        "gate_tasks_in_review": sorted(task_id for task_id, _, _ in reviewed),
                        "gate_task_attempts": sum(tries for _, tries, _ in reviewed),
                        "issuers": sorted(issuers)}
        finally:
            store.close()
    invariants = {"leases": leases, "worktrees": _worktree_invariant(swarm_dir_path, report_only),
                  "verdicts": verdicts}
    return invariants, tasks_done, tasks_total


def _run_iteration(index: int, args: argparse.Namespace, root: Path, base_correlation: str,
                   timeout_s: float | None) -> dict[str, Any]:
    swarm_dir_path = Path(tempfile.mkdtemp(prefix=f"swarm-soak-{index}-"))
    correlation_id = f"{base_correlation}-{index}" if base_correlation else str(uuid.uuid4())
    cmd: list[str] = [sys.executable, str(ROOT / "scripts" / "swarm_selfhost.py"),
           "--brief", str(args.brief), "--pattern", str(args.pattern), "--risk-class", str(args.risk_class),
           "--swarm-dir", str(swarm_dir_path), "--correlation-id", correlation_id,
           "--root", str(root), "--json"]
    timed_out = False
    evidence: dict[str, Any] = {}
    step_errors: list[str] = []
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, cwd=root)
    except subprocess.TimeoutExpired:
        timed_out = True
        step_errors.append(f"swarm_selfhost: timed out after {(timeout_s if timeout_s is not None else 0.0):.3g}s (seconds cap)")
    except OSError as exc:
        step_errors.append(f"swarm_selfhost: could not start ({type(exc).__name__}: {exc})")
    else:
        parsed = _parse_json(proc.stdout or "")
        if parsed is None:
            step_errors.append(f"swarm_selfhost: exit {proc.returncode}: {_excerpt(proc.stderr or proc.stdout, proc.returncode)}")
        else:
            evidence = parsed
            if isinstance(evidence.get("correlation_id"), str) and evidence["correlation_id"]:
                correlation_id = evidence["correlation_id"]
            if proc.returncode not in (0, 1):  # 1 is a finding-fail; the evidence/store adjudicates it
                step_errors.append(f"swarm_selfhost: exit {proc.returncode}: {_excerpt(proc.stderr, proc.returncode)}")
    invariants, tasks_done, tasks_total = _invariants(swarm_dir_path, correlation_id, evidence)
    raw_tasks: Any = evidence.get("tasks")
    evidence_tasks: list[Any] = raw_tasks if isinstance(raw_tasks, list) else []
    all_done = (not timed_out and bool(evidence_tasks)
                and all(isinstance(t, dict) and t.get("state") == "DONE" for t in evidence_tasks))
    blocked: list[Any] = list(evidence.get("blocked_reasons") or []) + step_errors
    enforced_ok = all(bool(inv["ok"]) for inv in invariants.values())
    return {"index": index, "correlation_id": correlation_id, "swarm_dir": str(swarm_dir_path),
            "tasks_done": tasks_done, "tasks_total": tasks_total, "all_done": all_done,
            "timed_out": timed_out, "invariants": invariants, "blocked_reasons": blocked,
            "ok": bool(all_done and enforced_ok)}


def _canned_invariants() -> dict[str, Any]:
    return {"leases": {"ok": True, "leaked": [], "leaked_count": 0, "checked_tasks": 0},
            "worktrees": {"ok": True, "report_only": False, "registry_present": False,
                          "registered": 0, "open": [], "open_count": 0},
            "verdicts": {"ok": True, "recorded_rows": 0, "expected_rows": 0,
                         "gate_tasks_in_review": [], "gate_task_attempts": 0, "issuers": []}}



def _blocked_summary(iterations: list[dict[str, Any]]) -> str:
    return "; ".join(
        f" [{int(entry['index'])}] " + "; ".join(str(r) for r in reasons)
        for entry in iterations
        if isinstance(reasons := entry.get("blocked_reasons"), list) and reasons
    )


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    if args.iterations < 1:
        raise SwarmError(ErrorCode.E_INPUT, f"--iterations must be >= 1, got {args.iterations}")
    if args.seconds < 0:
        raise SwarmError(ErrorCode.E_INPUT, f"--seconds must be >= 0, got {args.seconds}")
    base_correlation: str = ctx.correlation_id or ""
    if ctx.dry_run:
        dry_iterations: list[dict[str, Any]] = [{"index": i, "correlation_id": f"{base_correlation}-{i}" if base_correlation else "",
                       "swarm_dir": "", "tasks_done": 0, "tasks_total": 0, "all_done": False,
                       "timed_out": False, "dry_run": True, "invariants": _canned_invariants(),
                       "blocked_reasons": [], "ok": True}
                      for i in range(1, int(args.iterations) + 1)]
        return {"status": "ok", "dry_run": True, "correlation_id": base_correlation,
                "iterations": dry_iterations, "iterations_requested": args.iterations,
                "iterations_completed": len(dry_iterations), "seconds": args.seconds, "elapsed_s": 0.0,
                "stopped_reason": "",
                "summary": f"dry-run: would run swarm_selfhost.py in {args.iterations} fresh store(s)"
                           + (f" bounded by {args.seconds:g}s" if args.seconds else "")
                           + ", checking leases/worktrees/verdicts after each"}
    root = ctx.root.resolve()
    started = time.monotonic()
    deadline = started + args.seconds if args.seconds > 0 else None
    iterations: list[dict[str, Any]] = []

    def soak_once(index: int) -> str | None:
        """Run iteration `index`; the answer is why the soak must stop, if it must."""
        timeout_s: float | None = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "seconds_cap"
            timeout_s = remaining
        entry = _run_iteration(index, args, root, base_correlation, timeout_s)
        iterations.append(entry)
        return "seconds_cap" if entry["timed_out"] else None

    stopped_reason = kernel.first(soak_once, range(1, args.iterations + 1)) or ""
    elapsed = round(time.monotonic() - started, 3)
    all_ok = (not stopped_reason and len(iterations) == int(args.iterations)
              and all(bool(entry["ok"]) for entry in iterations))
    total_done: int = sum(int(e["tasks_done"]) for e in iterations)
    blocked_summary: str = _blocked_summary(iterations)
    result: dict[str, Any] = {
        "status": "ok" if all_ok else "fail",
        "correlation_id": base_correlation,
        "iterations": iterations, "iterations_requested": args.iterations,
        "iterations_completed": len(iterations), "seconds": args.seconds, "elapsed_s": elapsed,
        "stopped_reason": stopped_reason,
        "summary": (f"soak: {len(iterations)}/{args.iterations} iteration(s), "
                    f"{total_done} tasks DONE, invariants hold"
                    if all_ok else
                    f"soak: failed after {len(iterations)}/{args.iterations} iteration(s)"
                    + (f" ({stopped_reason})" if stopped_reason else "")
                    + (f"; {blocked_summary}" if blocked_summary else "")),
    }
    if args.out:
        out_path = Path(str(args.out))
        if out_path.parent != Path(""):
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
        result["out"] = str(out_path)
    return result


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--iterations", type=int, default=3, help="self-hosting iterations, each in a fresh store (default 3)")
    p.add_argument("--seconds", type=float, default=0, help="wall-clock cap in seconds; 0 = iterations only (nightly: 7200)")
    p.add_argument("--brief", default=DEFAULT_BRIEF, help="brief text forwarded to swarm_selfhost.py (orch_plan --brief-text)")
    p.add_argument("--pattern", default="feature", help="orch_plan pattern forwarded to swarm_selfhost.py (default feature)")
    p.add_argument("--risk-class", default="medium", help="orch_plan risk class forwarded to swarm_selfhost.py (default medium)")
    p.add_argument("--out", default=None, help="write the evidence JSON to this path")


if __name__ == "__main__":
    sys.exit(AgentScript("A05", "swarm_soak", run, description=__doc__, add_args=add_args).main())
