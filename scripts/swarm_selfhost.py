#!/usr/bin/env python3
"""Phase 8 self-hosting acceptance harness: drive a real meta-task through this swarm's own runner.

  python3 scripts/swarm_selfhost.py [--brief TEXT] [--pattern feature] [--out PATH] [--json]

Creates a fresh SWARM_DIR (tempfile.mkdtemp unless --swarm-dir is given), plans the brief with
scripts/orch_plan.py, runs scripts/swarm_run.py --dry-run, then scripts/orch_status.py -- every
step as a subprocess against the fresh dir with a throwaway SWARM_SIGNING_KEY so gates can record.
Evidence is read back from the Task Store and events.jsonl of that fresh dir. Exit 0 (AgentScript
status "ok") only when every task is DONE; otherwise status "fail" (exit 1) and each blocked reason
is printed -- a non-DONE task is never forced or relabelled.

The AgentScript --dry-run flag is the usual canned contract: it reports what would run and creates
nothing (the harness's real work already uses swarm_run's own --dry-run, so no live agent runs).
"""
from __future__ import annotations
import json
import os
import secrets
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import ROOT, AgentScript  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402

DEFAULT_BRIEF = (
    "Self-hosting acceptance: verify correlation ids propagate through a swarm dry-run end to end "
    "(Phase 6 evidence)"
)
_STEP_TIMEOUT_S = 600
# Child env keys that must not leak into the fresh run: inherited ids/session markers would name the
# wrong task, a simulated-failure or substrate setting would change the meta-run's outcome.
_CHILD_DROP = (
    "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SWARM_AGENT_SESSION", "SWARM_CHILD",
    "SWARM_DRYRUN_FAIL", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE",
    "SWARM_REQUIRE_KEY", "SWARM_ALLOW_INSECURE_DEV_KEY", "SUBSTRATE_URL", "GSD_ENGINE",
)


def _parse_json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _excerpt(proc: subprocess.CompletedProcess[str]) -> str:
    lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
    return lines[-1][:500] if lines else f"exit {proc.returncode} with no output"


def _run_step(name: str, cmd: list[str], env: dict[str, str], root: Path,
              steps: list[dict[str, Any]], step_errors: list[str]) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_STEP_TIMEOUT_S, env=env, cwd=root)
    except subprocess.TimeoutExpired:
        steps.append({"script": name, "exit_code": None, "timed_out": True})
        step_errors.append(f"{name}: timed out after {_STEP_TIMEOUT_S}s")
        return None
    except OSError as exc:
        steps.append({"script": name, "exit_code": None})
        step_errors.append(f"{name}: could not start ({type(exc).__name__}: {exc})")
        return None
    steps.append({"script": name, "exit_code": proc.returncode})
    data = _parse_json(proc.stdout or "")
    if proc.returncode not in (0, 1):  # 1 is a finding-fail (e.g. run incomplete); the store adjudicates it
        step_errors.append(f"{name}: exit {proc.returncode}: {_excerpt(proc)}")
    elif data is not None and data.get("status") == "error":
        step_errors.append(f"{name}: {data.get('error', {})}")
    return data


def _blocked_reason(store: TaskStore, task: dict[str, Any]) -> str:
    tid, state = task["task_id"], task["state"]
    detail = ""
    try:
        history = store.history(tid)
    except Exception:  # noqa: BLE001 - a missing history row must not hide the task's state
        history = []
    if history and history[-1].get("reason"):
        detail = str(history[-1]["reason"])
    if not detail:
        notes = task.get("notes_json") or {}
        for key in ("error", "needs", "last_error"):
            if notes.get(key):
                detail = json.dumps(notes[key], default=str)[:500] if not isinstance(notes[key], str) else notes[key][:500]
                break
    return f"{tid}: state={state}" + (f"; {detail}" if detail else "")


def _collect(swarm_dir_path: Path, correlation_id: str, status_data: dict[str, Any] | None,
             step_errors: list[str]) -> dict[str, Any]:
    seen: set[str] = {correlation_id}
    tasks: list[dict[str, Any]] = []
    blocked: list[str] = []
    events_file = swarm_dir_path / "events.jsonl"
    if events_file.exists():
        for line in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
            rec = _parse_json(line)
            if rec is None:
                continue
            for holder in (rec, rec.get("payload") if isinstance(rec.get("payload"), dict) else {}):
                cid = holder.get("correlation_id")
                if isinstance(cid, str) and cid:
                    seen.add(cid)
    db = swarm_dir_path / "tasks.db"
    if db.exists():
        store = TaskStore(db, read_only=True)
        try:
            rows = store.list(correlation_id=correlation_id)
            for row in rows:
                if row.get("correlation_id"):
                    seen.add(str(row["correlation_id"]))
                tasks.append({"id": row["task_id"], "state": row["state"]})
                if row["state"] != "DONE":
                    blocked.append(_blocked_reason(store, row))
        finally:
            store.close()
    if not tasks and status_data and isinstance(status_data.get("tasks"), list):
        for row in status_data["tasks"]:
            if isinstance(row, dict) and row.get("task_id"):
                tasks.append({"id": row["task_id"], "state": row.get("state", "")})
                if row.get("state") != "DONE":
                    blocked.append(f"{row['task_id']}: state={row.get('state', '')}")
    if not tasks:
        blocked.append(f"no tasks found in task store for correlation {correlation_id}")
    all_done = bool(tasks) and all(t["state"] == "DONE" for t in tasks)
    if not all_done:
        blocked.extend(step_errors)
    return {"correlation_id": correlation_id, "tasks": tasks,
            "correlation_ids_seen": sorted(seen), "blocked_reasons": blocked, "all_done": all_done}


def run(args, ctx) -> dict:
    if ctx.dry_run:
        return {"status": "ok", "dry_run": True, "correlation_id": ctx.correlation_id,
                "pattern": args.pattern, "risk_class": args.risk_class, "brief": args.brief,
                "tasks": [], "correlation_ids_seen": [ctx.correlation_id] if ctx.correlation_id else [],
                "blocked_reasons": [],
                "summary": f"dry-run: would plan pattern={args.pattern} risk={args.risk_class} in a fresh "
                           "SWARM_DIR, run swarm_run.py --dry-run, then orch_status.py"}
    root = ctx.root.resolve()
    correlation_id = ctx.correlation_id or str(uuid.uuid4())
    swarm_dir_path = (Path(args.swarm_dir).resolve() if args.swarm_dir
                      else Path(tempfile.mkdtemp(prefix="swarm-selfhost-")))
    swarm_dir_path.mkdir(parents=True, exist_ok=True)

    env = {k: v for k, v in os.environ.items() if k not in _CHILD_DROP}
    env["SWARM_DIR"] = str(swarm_dir_path)
    env["SWARM_SIGNING_KEY"] = secrets.token_hex(32)
    env["SWARM_PURE_PYTHON"] = "1"

    scripts = ROOT / "scripts"
    steps: list[dict[str, Any]] = []
    step_errors: list[str] = []
    plan_data = _run_step("orch_plan", [sys.executable, str(scripts / "orch_plan.py"),
                                        "--brief-text", args.brief, "--pattern", args.pattern,
                                        "--risk-class", args.risk_class,
                                        "--correlation-id", correlation_id,
                                        "--root", str(root), "--json"], env, root, steps, step_errors)
    if plan_data and isinstance(plan_data.get("correlation_id"), str) and plan_data["correlation_id"]:
        correlation_id = plan_data["correlation_id"]
    _run_step("swarm_run", [sys.executable, str(scripts / "swarm_run.py"), "--dry-run",
                            "--correlation-id", correlation_id, "--repo", str(root), "--json"],
              env, root, steps, step_errors)
    status_data = _run_step("orch_status", [sys.executable, str(scripts / "orch_status.py"),
                                            "--correlation-id", correlation_id,
                                            "--root", str(root), "--json"], env, root, steps, step_errors)

    evidence = _collect(swarm_dir_path, correlation_id, status_data, step_errors)
    all_done = evidence.pop("all_done")
    result: dict[str, Any] = {
        **evidence,
        "status": "ok" if all_done else "fail",
        "pattern": args.pattern, "risk_class": args.risk_class, "brief": args.brief,
        "swarm_dir": str(swarm_dir_path), "steps": steps,
        "summary": (f"selfhost {args.pattern}: {len(evidence['tasks'])} tasks all DONE for correlation "
                    f"{correlation_id}" if all_done else
                    f"selfhost {args.pattern}: blocked for correlation {correlation_id}: "
                    + "; ".join(evidence["blocked_reasons"])),
    }
    if args.out:
        out_path = Path(args.out)
        if out_path.parent != Path(""):
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
        result["out"] = str(out_path)
    return result


def add_args(p):
    p.add_argument("--brief", default=DEFAULT_BRIEF, help="brief text seeded into the fresh swarm (orch_plan --brief-text)")
    p.add_argument("--pattern", default="feature", help="orch_plan pattern (default feature)")
    p.add_argument("--risk-class", default="medium", help="orch_plan risk class (default medium)")
    p.add_argument("--swarm-dir", default=None, help="SWARM_DIR for the meta-run (default: a fresh tempfile.mkdtemp)")
    p.add_argument("--out", default=None, help="write the evidence JSON to this path")


if __name__ == "__main__":
    sys.exit(AgentScript("A01", "swarm_selfhost", run, description=__doc__, add_args=add_args).main())
