#!/usr/bin/env python3
"""Core -> Swarm dispatch entry (E15, P-SPE-20 Phase 5): record one Core work order into Swarm.

  python3 scripts/core_dispatch.py --work-order ORDER.json [--prompt TEXT] [--json]
  python3 scripts/core_dispatch.py --work-order - < ORDER.json   # read the order from stdin
  python3 scripts/core_dispatch.py --work-order ORDER.json --dry-run --json
  python3 scripts/core_dispatch.py --dry-run --json              # canned status record, no input read

The stable code path a gsd-pstack suite entry invokes to dispatch its
execution to Swarm (swarm/core_dispatch.py, contract core.work-order.v1):
the work order Core's runner minted (runner.dispatch -> work_order) is
validated fail-closed and recorded in the Task Store under the
correlation core-<core run_id>, assigned to A01, PLANNED, with a
core.dispatch.received runlog record teed on the closed substrate
vocabulary. The printed record is the swarm run reference the Core
caller cites (correlation id + task id).

Built on swarm.script_base.AgentScript, so the repo's script contract
holds: --dry-run --json prints a status record and writes nothing to
the Task Store (validation only, when an order is supplied); exit
codes 0 = dispatched / already-dispatched / dry-run ok, 1 = refused
(status "fail" with the typed finding), 2 = usage / error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from swarm.core_dispatch import (  # noqa: E402
    CONTRACT,
    CoreDispatchRefused,
    correlation_for,
    dispatch_work_order,
    parse_work_order,
    task_id_for,
)
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.script_base import AgentScript, Ctx  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402


def _load_order(spec: str) -> Any:
    text = sys.stdin.read() if spec == "-" else Path(spec).read_text(encoding="utf-8")
    return json.loads(text)


def _add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--work-order", default=None,
                   help="path to the work-order JSON file, or - for stdin (required outside --dry-run)")
    p.add_argument("--prompt", default=None,
                   help="the dispatch prompt (recorded hash-only, never in clear)")


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    if args.dry_run and not args.work_order:
        return {"status": "ok", "contract": CONTRACT, "dry_run": True,
                "note": "no work order supplied; nothing validated, nothing written"}
    if not args.work_order:
        raise SwarmError(ErrorCode.E_INPUT, "--work-order is required outside --dry-run")
    try:
        raw = _load_order(args.work_order)
    except (OSError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot read work order: {exc}") from exc

    if ctx.dry_run:
        try:
            order = parse_work_order(raw)
        except CoreDispatchRefused as refused:
            return {"status": "fail", "contract": CONTRACT, "dry_run": True,
                    **refused.finding.as_dict()}
        return {"status": "ok", "contract": CONTRACT, "dry_run": True,
                "would_dispatch": {
                    "correlation_id": correlation_for(str(order["run_id"])),
                    "task_id": task_id_for(str(order["run_id"])),
                    "core_run_id": order["run_id"],
                    "tool": order["tool"],
                    "workbook": order["workbook"],
                }}

    store = TaskStore()
    try:
        return dispatch_work_order(store, raw, prompt=args.prompt)
    except CoreDispatchRefused as refused:
        return {"status": "fail", "contract": CONTRACT, **refused.finding.as_dict()}
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(AgentScript(
        "A01", "core_dispatch", run,
        description="Record one Core (gsd-pstack) work order's dispatch into Swarm (E15).",
        add_args=_add_args).main())
