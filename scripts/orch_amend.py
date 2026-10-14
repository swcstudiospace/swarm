#!/usr/bin/env python3
"""A01 — atomically amend inputs, dependencies and acceptance of unleased tasks.

  python3 scripts/orch_amend.py --correlation-id <id> --reason "pin contract" --changes changes.json --json

changes.json is {"changes": [{"task_id", "pin_inputs", "add_dependencies", "add_acceptance"}, ...]}.
pin_inputs entries are {"kind", "uri", "version", "digest"} with digest sha256:<64 lowercase hex>.
Only PLANNED, BLOCKED and RETRY tasks in that correlation can change, and only by appending.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.paths import swarm_dir  # noqa: E402
from swarm.script_base import AgentScript, check_task_id  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402
from scripts.orch_plan import _execution_result, _tasks_from_store, _write_text_atomic  # noqa: E402

_MAX_REQUEST_BYTES = 1_048_576


def _controller_guard(ctx) -> None:
    if ctx.agent_id != "A01" or ctx.dry_run or any(
            os.environ.get(name) == "1" for name in ("SWARM_CHILD", "SWARM_AGENT_SESSION")):
        raise SwarmError(ErrorCode.E_POLICY, "task amendment requires the trusted A01 controller")
    if os.environ.get("SWARM_AGENT") not in (None, "", "A01", "a01-orchestrator"):
        raise SwarmError(ErrorCode.E_POLICY, "task amendment requires the trusted A01 controller")


def _load_changes(args) -> list:
    if bool(args.changes) == bool(args.changes_json):
        raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid")
    if args.changes_json:
        raw = args.changes_json
    else:
        try:
            raw = Path(args.changes).read_text(encoding="utf-8")
        except OSError:
            raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid") from None
    if len(raw.encode("utf-8")) > _MAX_REQUEST_BYTES:
        raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid") from None
    if isinstance(body, dict):
        if set(body) != {"changes"}:
            raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid")
        body = body["changes"]
    if not isinstance(body, list):
        raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid")
    return body


def _publish(store: TaskStore, ctx, corr: str) -> str:
    tasks = _tasks_from_store(store, corr)
    plan_path = swarm_dir(ctx.root, create=True) / "plans" / f"{check_task_id(corr, 'correlation id')}.json"
    previous = {}
    if plan_path.exists():
        try:
            loaded = json.loads(plan_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = {k: v for k, v in loaded.items() if k != "tasks"}
        except (OSError, json.JSONDecodeError):
            previous = {}
    previous["correlation_id"] = corr
    previous["tasks"] = tasks
    _write_text_atomic(plan_path, json.dumps(previous, indent=2))
    return str(plan_path)


def run(args, ctx) -> dict:
    if ctx.dry_run and not ctx.correlation_id and not args.changes and not args.changes_json:
        return {"status": "ok", "dry_run": True, "summary": "dry-run: amendment not applied"}
    _controller_guard(ctx)
    if not ctx.correlation_id:
        raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid")
    corr = check_task_id(ctx.correlation_id, "correlation id")
    if not isinstance(args.reason, str):
        raise SwarmError(ErrorCode.E_INPUT, "amendment request invalid")
    changes = _load_changes(args)
    store = TaskStore(root=ctx.root)
    amended = store.amend(corr, args.reason, changes, root=ctx.root)
    plan_file = _publish(store, ctx, corr)
    ctx.emit("task.amended", {"correlation_id": corr, "task_ids": amended["amended_task_ids"],
                              "idempotent": amended["idempotent"], "reason": args.reason.strip()})
    tasks = _tasks_from_store(store, corr)
    identities = [{"task_id": t["task_id"], "state": t["state"], "attempt": t["attempt"],
                   "agent_id": t["agent_id"], "capability": t["capability"], "risk_class": t["risk_class"],
                   "budget": t["budget"], "outputs": t["outputs"], "inputs": t["inputs"],
                   "depends_on": t["depends_on"], "acceptance": t["acceptance"]}
                  for t in amended["tasks"]]
    result = {"status": "ok", "correlation_id": corr, "idempotent": amended["idempotent"],
              "amended_task_ids": amended["amended_task_ids"], "identities": identities,
              "tasks": tasks, "plan_file": plan_file,
              "summary": f"amended {len(amended['amended_task_ids'])} task(s) in {corr}"}
    try:
        result = _execution_result(store, ctx, result)
    except SwarmError:
        raise
    except Exception:
        raise SwarmError(ErrorCode.E_CONTRACT, "controller assignment could not be produced") from None
    return result


def add_args(p):
    p.add_argument("--reason", default=None)
    p.add_argument("--changes", default=None, help="JSON file of the amendment batch")
    p.add_argument("--changes-json", default=None, help="inline JSON object or array of changes")


if __name__ == "__main__":
    sys.exit(AgentScript("A01", "orch_amend", run, description=__doc__, add_args=add_args).main())
