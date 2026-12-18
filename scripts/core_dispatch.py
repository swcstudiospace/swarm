#!/usr/bin/env python3
"""Core -> Swarm dispatch entry (E15, P-SPE-20 Phase 5): record one Core work order into Swarm.

  python3 scripts/core_dispatch.py --work-order ORDER.json [--prompt TEXT] [--json]
  python3 scripts/core_dispatch.py --work-order - < ORDER.json   # read the order from stdin
  python3 scripts/core_dispatch.py --work-order ORDER.json --dry-run --json

The stable code path a gsd-pstack suite entry invokes to dispatch its
execution to Swarm (swarm/core_dispatch.py, contract core.work-order.v1):
the work order Core's runner minted (runner.dispatch -> work_order) is
validated fail-closed and recorded in the Task Store under the
correlation core-<core run_id>, assigned to A01, PLANNED, with a
core.dispatch.received runlog record teed on the closed substrate
vocabulary. The printed record is the swarm run reference the Core
caller cites (correlation id + task id).

--dry-run validates the order and prints the record it WOULD create;
it writes nothing (no store, no runlog record). Exit codes: 0 =
dispatched (or already-dispatched / dry-run valid), 1 = refused
(typed finding on stderr, or as JSON with --json), 2 = usage error.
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
from swarm.errors import SwarmError  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402


def _load_order(spec: str) -> Any:
    text = sys.stdin.read() if spec == "-" else Path(spec).read_text(encoding="utf-8")
    return json.loads(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="core_dispatch.py",
        description="Record one Core (gsd-pstack) work order's dispatch into Swarm (E15).")
    parser.add_argument("--work-order", required=True,
                        help="path to the work-order JSON file, or - for stdin")
    parser.add_argument("--prompt", default=None,
                        help="the dispatch prompt (recorded hash-only, never in clear)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate only; print the would-be record and write nothing")
    parser.add_argument("--json", action="store_true", help="print the record as JSON")
    args = parser.parse_args(argv)

    try:
        raw = _load_order(args.work_order)
    except (OSError, ValueError) as exc:
        print(f"core_dispatch: cannot read work order: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        try:
            order = parse_work_order(raw)
        except CoreDispatchRefused as refused:
            payload = {"contract": CONTRACT, "status": "refused", **refused.finding.as_dict()}
            print(json.dumps(payload, indent=2) if args.json else
                  f"refused ({refused.finding.reason}): {refused.finding.detail}",
                  file=sys.stderr if not args.json else sys.stdout)
            return 1
        record = {
            "contract": CONTRACT,
            "status": "would-dispatch",
            "correlation_id": correlation_for(str(order["run_id"])),
            "task_id": task_id_for(str(order["run_id"])),
            "core_run_id": order["run_id"],
            "tool": order["tool"],
            "workbook": order["workbook"],
            "dry_run": True,
        }
        print(json.dumps(record, indent=2) if args.json else
              f"would dispatch core run {order['run_id']} as {record['task_id']} "
              f"under {record['correlation_id']}")
        return 0

    store = TaskStore()
    try:
        record = dispatch_work_order(store, raw, prompt=args.prompt)
    except CoreDispatchRefused as refused:
        if args.json:
            print(json.dumps({"contract": CONTRACT, "status": "refused",
                              **refused.finding.as_dict()}, indent=2))
        else:
            print(f"refused ({refused.finding.reason}): {refused.finding.detail}", file=sys.stderr)
        return 1
    except SwarmError as err:
        print(f"core_dispatch: {err}", file=sys.stderr)
        return 1
    finally:
        store.close()

    print(json.dumps(record, indent=2) if args.json else
          f"{record['status']}: core run {record['core_run_id']} -> task {record['task_id']} "
          f"under {record['correlation_id']} (state {record['state']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
