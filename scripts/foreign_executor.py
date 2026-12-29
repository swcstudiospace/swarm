#!/usr/bin/env python3
"""Reference foreign executor for the SW-5 dispatch contract.

A real, separate process implementing the foreign side of
`swarm-foreign-dispatch.v1` for the generic `external` kind (and any
kind it is told to serve): it watches an outbox directory, claims
offered dispatches (first claim wins), heartbeats its lease while
working, runs the envelope's `work.command` argv in its workdir,
and writes the terminal result back to the surface.

Sibling kinds (ultrathink / realm / gsd) get their own receivers in
their own programs; this worker is the contract's reference
implementation and the proof harness for cross-process dispatch.
An envelope without a command fails honestly: this worker executes
command work only, and says so in the result.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from swarm.foreign_dispatch import OutboxSurface  # noqa: E402
from swarm.paths import swarm_dir  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402
from swarm.continuum import kernel  # noqa: E402


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _execute(surface: OutboxSurface, envelope: dict, args) -> bool:
    """Claim and work one dispatch; True when this worker claimed it."""
    dispatch_id = envelope["dispatch_id"]
    name = args.name or f"{args.kind}-worker"
    claim = surface.claim(dispatch_id, name, now=_now())
    if claim is None:
        return False  # another worker won the claim, or it is already terminal
    command = (envelope.get("work") or {}).get("command")
    if not command:
        surface.complete(dispatch_id, name, {
            "state": "failed",
            "summary_md": "envelope carries no work.command; this worker executes command work only",
        }, now=_now())
        return True
    ttl = int(claim.get("ttl_s") or 900)
    stop = threading.Event()

    def _beat() -> None:
        def beat(period: float) -> float | kernel.Land[None]:
            if stop.wait(period):
                return kernel.Land(None)
            surface.heartbeat(dispatch_id, name, now=_now())
            return period

        kernel.drive(beat, max(1.0, ttl / 3.0))

    beater = threading.Thread(target=_beat, daemon=True)
    beater.start()
    try:
        proc = subprocess.run([str(c) for c in command], cwd=str(args.workdir),
                              capture_output=True, text=True, errors="replace", timeout=args.command_timeout)
        output = (proc.stdout or "") + (proc.stderr or "")
        exit_code: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        output = f"command timed out after {args.command_timeout}s"
        exit_code = None
    except OSError as exc:  # a missing or unrunnable binary is this dispatch's failure, not the worker's
        output = f"command could not start: {exc}"
        exit_code = None
    finally:
        stop.set()
    artifacts = [line.split(":", 1)[1].strip() for line in output.splitlines()
                 if line.startswith("artifact:") and line.split(":", 1)[1].strip()]
    tail = "\n".join(output.strip().splitlines()[-5:])
    if exit_code == 0:
        surface.complete(dispatch_id, name, {
            "state": "completed",
            "summary_md": tail or f"command completed: {' '.join(str(c) for c in command)}",
            "artifacts": artifacts,
            "exit_code": 0,
        }, now=_now())
    else:
        surface.complete(dispatch_id, name, {
            "state": "failed",
            "summary_md": (tail or f"command failed (exit {exit_code})")[:2000],
            "exit_code": exit_code,
        }, now=_now())
    return True


class _Poll(NamedTuple):
    """The serve loop between passes: when to give up, and how many dispatches were served."""

    deadline: float
    served: int


def run(args, ctx) -> dict[str, Any]:
    outbox = Path(args.outbox) if args.outbox else swarm_dir(ctx.root) / "foreign"
    if ctx.dry_run:
        return {"status": "ok", "outbox": str(outbox), "kind": args.kind, "served": 0,
                "summary": f"dry-run: would serve {args.kind} dispatches from {outbox}"}
    surface = OutboxSurface(outbox)

    def serve(dispatch_id: str) -> bool:
        envelope = surface.envelope(dispatch_id)
        if envelope is None:
            return False
        executor = envelope.get("executor") or {}
        if executor.get("kind") != args.kind:
            return False
        if args.target is not None and executor.get("target") not in (None, args.target):
            return False
        if surface.status(dispatch_id, now=_now()) not in ("offered", "expired"):
            return False
        return _execute(surface, envelope, args)

    def poll(state: _Poll) -> _Poll | kernel.Land[int]:
        worked = sum(map(serve, surface.list_dispatch_ids()))
        served = state.served + worked
        if args.once or time.monotonic() > state.deadline:
            return kernel.Land(served)
        deadline = time.monotonic() + args.max_wait_s if worked else state.deadline
        time.sleep(args.poll_s)
        return _Poll(deadline, served)

    served = kernel.drive(poll, _Poll(time.monotonic() + args.max_wait_s, 0))
    return {"status": "ok", "outbox": str(outbox), "kind": args.kind, "served": served,
            "summary": f"served {served} dispatch(es) from {outbox}"}


def add_args(parser) -> None:
    parser.add_argument("--outbox", help="the dispatch outbox directory (default: <swarm dir>/foreign)")
    parser.add_argument("--kind", default="external", help="executor kind to serve")
    parser.add_argument("--target", default=None, help="only serve envelopes naming this target")
    parser.add_argument("--name", default=None, help="claimed_by identity (default: <kind>-worker)")
    parser.add_argument("--workdir", default=".", help="working directory for commands")
    parser.add_argument("--poll-s", type=float, default=0.5)
    parser.add_argument("--max-wait-s", type=float, default=30.0,
                        help="in watch mode, exit after this long with no new dispatch")
    parser.add_argument("--command-timeout", type=float, default=600.0)
    parser.add_argument("--once", action="store_true", help="serve what is offered now, then exit")


if __name__ == "__main__":
    sys.exit(AgentScript(
        "A01", "foreign_executor", run,
        description=__doc__, add_args=add_args,
    ).main())
