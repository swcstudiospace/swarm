#!/usr/bin/env python3
"""A01 — live view of every swarm run: state, elapsed time, last activity (the data behind the omp third bar).

  python3 scripts/swarm_live.py                       # compact table for the latest correlation
  python3 scripts/swarm_live.py --json                # the swarm.live.v1 document
  python3 scripts/swarm_live.py --watch 2             # redraw every 2 s until interrupted
  python3 scripts/swarm_live.py --correlation-id <id> --root /path/to/repo

Reads `<swarm_dir>/live.json` when a scheduler wrote it within three heartbeats, otherwise derives the same view from the
Task Store and the run log (so an in-session run shows up too). Read-only; --dry-run prints a canned sample.
"""
from __future__ import annotations
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.clock import SYSTEM_CLOCK, format_elapsed  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.paths import swarm_dir  # noqa: E402
from swarm.runlog import digest_events  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402
from swarm import live_truth, telemetry  # noqa: E402
from swarm.continuum import kernel  # noqa: E402
from typing import NamedTuple  # noqa: E402

_ACTIVE = ("running", "handing_off", "starting", "queued", "waiting")
_MARK = {"running": "●", "handing_off": "⇄", "starting": "○", "queued": "○", "waiting": "◌", "completed": "✓",
         "failed": "✕", "cancelled": "⊘", "timed_out": "⏱"}


def _sample() -> dict:
    """Deterministic canned document for --dry-run (no files read or written)."""
    def row(rid, agent, state, el, since, act, calls, stalled=False):
        return {"run_id": rid, "task_id": rid.rsplit(".a", 1)[0], "agent": agent, "state": state, "attempt": 1,
                "elapsed_s": el, "state_elapsed_s": el, "since_activity_s": since, "stalled": stalled, "activity": act,
                "tool_calls": calls, "last_tool": "edit" if act else None, "parent": None, "handover_in": None,
                "handover_out": None, "error": None}
    rows = [row("T0000-be.a1", "a05-backend", "running", 72.0, 3.2, "edit swarm/x.py", 12),
            row("T0000-qa.a1", "a08-qa", "queued", 5.0, None, None, 0),
            row("T0000-req.a1", "a02-requirements", "completed", 40.0, None, None, 3)]
    return telemetry.build_snapshot(rows, correlation_id="dry-run", seq=1, updated_wall=1_760_000_000.0, elapsed_s=72.0,
                                    max_parallel=4, effective_parallel=4, degraded=None)


def _current(root: Path, correlation_id: str | None) -> tuple[dict, str]:
    """(snapshot, source): a fresh live.json (elapsed extrapolated by its age) or one derived from the Task Store; when
    derivation is unavailable, a minimal document labelled stale (never presented as live)."""
    now = SYSTEM_CLOCK.wall()
    doc, source, _stale = live_truth.read_truth(root, correlation_id=correlation_id, clock=SYSTEM_CLOCK)
    if source == "live.json":
        # Regenerated live.json is canonical bytes (sorted keys), so a fresh
        # file loads with `correlation_id` first; keep the historical wire
        # shape (`schema` first) for the frame printer and its consumers.
        doc = {"schema": doc["schema"], **{k: v for k, v in doc.items() if k != "schema"}}
    if source == "live.json":
        age = max(0.0, now - float(doc["updated_wall"]))

        def extrapolate(r: dict) -> None:
            r["elapsed_s"] += age
            r["state_elapsed_s"] += age
            if r.get("since_activity_s") is not None:
                r["since_activity_s"] += age

        # consumer-side extrapolation; wall-based because the producer is another process
        kernel.each(extrapolate, (r for r in doc["runs"] if r["state"] in _ACTIVE))
        doc["swarm"]["elapsed_s"] += age if doc["swarm"]["state"] == "running" else 0.0
    return doc, source

def _host_section() -> dict:
    """Read-only host snapshot + admission thresholds, computed fail-open (never raises).

    The import is local: ``swarm.host_admission`` is owned by a parallel slice and must never
    create an import cycle at module load. Any failure yields ``{"available": False, ...}`` so
    the live view keeps working on hosts where probing is impossible.
    """
    try:
        from swarm.host_admission import AdmissionConfig, probe_host
        config = AdmissionConfig.from_env()
        health = probe_host(config)
        health_doc = {name: getattr(health, name, None) for name in
                      ("disk_free_bytes", "disk_total_bytes", "swap_used_bytes", "load1", "cores", "freeze_guard_held")}
        config_doc = {name: getattr(config, name, None) for name in
                      ("disk_critical_bytes", "disk_warn_bytes", "freeze_guard_path")}
        return {"available": True, "health": health_doc, "config": config_doc, "thresholds": dict(config_doc),
                **health_doc, **config_doc}
    except Exception as exc:  # noqa: BLE001 - fail-open: the live view must not die with the probe
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}


def _host_line(host: dict) -> str:
    """The single host line appended to the plain (text) output."""
    if not host.get("available"):
        return f"host: unavailable ({host.get('error') or 'unknown error'})"
    return (f"host: disk_free={host.get('disk_free_bytes')}B disk_total={host.get('disk_total_bytes')}B "
            f"swap_used={host.get('swap_used_bytes')}B load1={host.get('load1')} cores={host.get('cores')} "
            f"freeze_guard_held={host.get('freeze_guard_held')} disk_warn={host.get('disk_warn_bytes')}B "
            f"disk_critical={host.get('disk_critical_bytes')}B")



def _row(r: dict) -> str:
    state = "STALL" if r["stalled"] else r["state"]
    idle = format_elapsed(r["since_activity_s"]) if r.get("since_activity_s") is not None else "-"
    return (f"{_MARK.get(r['state'], '?'):<2}{r['agent'][:19]:<20}{state:<12}"
            f"{format_elapsed(r['elapsed_s']):<9}{idle:<8}{r.get('activity') or r.get('error') or ''}")


def _table(doc: dict) -> str:
    s = doc["swarm"]
    head = (f"swarm {s['state']} {format_elapsed(s['elapsed_s'])} | {s['running']} run | {s['queued']} queued | "
            f"{s['waiting']} wait | {s['completed']} done | {s['failed']} fail | {s['timed_out']} timeout | "
            f"{s['stalled']} stalled | slots {s['running']}/{s['effective_parallel']}")
    lines = [head, f"{'':2}{'AGENT':<20}{'STATE':<12}{'ELAPSED':<9}{'IDLE':<8}ACTIVITY"]
    lines.extend(map(_row, doc["runs"]))
    if not doc["runs"]:
        lines.append("(no runs)")
    if s.get("degraded"):
        lines.append(f"degraded: {s['degraded'].get('reason')}")
    return "\n".join(lines)


class _Watch(NamedTuple):
    """What the watch summary reports: the latest frame's source and host, and the frames printed."""

    source: str
    host: dict
    frames: int


def _watch(args, ctx, seen: _Watch) -> _Watch:
    """Redraw every ``args.watch`` seconds until ``--ticks`` frames or an interrupt."""

    def frame(state: _Watch) -> _Watch | kernel.Land[_Watch]:
        source, host, frames = state
        try:
            doc, source = _current(ctx.root, ctx.correlation_id)
            host = _host_section()
            print(json.dumps({**doc, "host": host}, separators=(",", ":")) if args.json
                  else "\x1b[2J\x1b[H" + _table(doc) + "\n" + _host_line(host), flush=True)
            frames += 1
            if args.ticks is None or frames < args.ticks:
                time.sleep(args.watch)
                return _Watch(source, host, frames)
        except KeyboardInterrupt:
            pass
        return kernel.Land(_Watch(source, host, frames))

    return kernel.drive(frame, seen)


def add_args(p):
    p.add_argument("--repo", dest="root", default=argparse.SUPPRESS, help="alias of --root")
    p.add_argument("--watch", type=float, metavar="SECONDS", help="redraw every SECONDS until interrupted")
    p.add_argument("--digest", action="store_true", help="print digest_events() for the resolved swarm dir's events.jsonl (with --json)")
    p.add_argument("--ticks", type=int, metavar="N", help="with --watch, stop after N frames")


def run(args, ctx) -> dict:
    if args.watch is not None and not args.watch > 0:
        raise SwarmError(ErrorCode.E_INPUT, f"--watch must be a number of seconds > 0, got {args.watch!r}")
    if args.ticks is not None and args.ticks < 1:
        raise SwarmError(ErrorCode.E_INPUT, f"--ticks must be >= 1, got {args.ticks!r}")
    if getattr(args, "digest", False):
        directory = swarm_dir(ctx.root, create=False)
        digest = digest_events(directory / "events.jsonl")
        return {"status": "ok", "source": "events.jsonl", "swarm_dir": str(directory), "digest": digest,
                **digest, "summary": f"events digest: {digest['records']} record(s), {len(digest['days'])} day(s)"}
    if ctx.dry_run:
        doc, source = _sample(), "dry-run"
    else:
        doc, source = _current(ctx.root, ctx.correlation_id)
    host = _host_section()
    if args.watch is not None and not ctx.dry_run:
        source, host, frames = _watch(args, ctx, _Watch(source, host, 0))
        return {"status": "ok", "source": source, "frames": frames, "host": host,
                "summary": f"watched {frames} frame(s)"}
    return {"status": "ok", "source": source, "live": doc, "host": host,
            "summary": _table(doc) + "\n" + _host_line(host)}


if __name__ == "__main__":
    sys.exit(AgentScript("A01", "swarm_live", run, description=__doc__, add_args=add_args).main())
