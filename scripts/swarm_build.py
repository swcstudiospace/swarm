#!/usr/bin/env python3
"""A11 — build-output ceiling report, plus opt-in idle-output eviction.

Default is report-only: per-worktree ``target/`` sizes, the shared cache
counted once, the total accounted, the current free-space ceiling band
(20/10 GiB, mirroring the Rust build ceiling), and an LRU eviction
advisory. ``--evict`` is the operator's approval for build output only:
it executes exactly the advisory plan and deletes only ``<path>/target``
dirs of idle worktrees -- never source, never a running build.

``SWARM_BUILD_ENFORCE=1`` arms the refuse band (read here, not in
``swarm.build_policy``); ``SWARM_BUILD_CEILING_GIB`` sets the default
build-output ceiling that ``--ceiling-gib`` overrides.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.build_policy import (  # noqa: E402
    BYTES_PER_GIB,
    ceiling_decision,
    eviction_plan,
    execute_eviction,
    measure_build_output,
)
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.runlog import emit as runlog_emit  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

_DEFAULT_CEILING_GIB = 20.0


def _enforce_from_env() -> bool:
    return os.environ.get("SWARM_BUILD_ENFORCE") == "1"


def _ceiling_gib_from_env() -> float:
    raw = os.environ.get("SWARM_BUILD_CEILING_GIB")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _DEFAULT_CEILING_GIB
        if value > 0:
            return value
    return _DEFAULT_CEILING_GIB


def _sample() -> dict:
    """Deterministic canned report for --dry-run (no files read or written)."""
    gib = BYTES_PER_GIB
    worktrees = [
        {"path": "/tmp/worktrees/old", "target": "/tmp/worktrees/old/target",
         "target_bytes": 4096, "bytes": 4096},
        {"path": "/tmp/worktrees/fresh", "target": "/tmp/worktrees/fresh/target",
         "target_bytes": 1024, "bytes": 1024},
    ]
    measured = {
        "worktrees": worktrees,
        "per_worktree": worktrees,
        "shared_cache": "/tmp/home/.cargo",
        "shared_cache_bytes": 2048,
        "total_worktree_bytes": 5120,
        "total_accounted": 7168,
        "total_accounted_bytes": 7168,
    }
    ceiling_bytes = int(_DEFAULT_CEILING_GIB * gib)
    entries = [
        {"path": "/tmp/worktrees/old", "target_bytes": 4096,
         "last_activity": 1_700_000_000, "running_build": False, "state": "idle"},
        {"path": "/tmp/worktrees/fresh", "target_bytes": 1024,
         "last_activity": 1_760_000_000, "running_build": False, "state": "idle"},
    ]
    decision = ceiling_decision(30 * gib, 100 * gib, enforce=_enforce_from_env())
    return {
        "measured": measured,
        "worktrees": worktrees,
        "shared_cache_bytes": 2048,
        "total_accounted": 7168,
        "total_accounted_bytes": 7168,
        "ceiling_bytes": ceiling_bytes,
        "ceiling": decision,
        "ceiling_decision": decision,
        "eviction_plan": eviction_plan(entries, ceiling_bytes),
        "eviction_advisory": eviction_plan(entries, ceiling_bytes),
    }


def _worktree_paths(root: Path, explicit: list[str]) -> list[str]:
    if explicit:
        return [str(Path(p).resolve()) for p in explicit]
    try:
        proc = subprocess.run(["git", "-C", str(root), "worktree", "list", "--porcelain"],
                              capture_output=True, text=True, check=False)
    except OSError:
        proc = None
    paths: list[str] = []
    if proc is not None and proc.returncode == 0:
        paths = [line[len("worktree "):].strip() for line in proc.stdout.splitlines()
                 if line.startswith("worktree ")]
    return paths or [str(root)]


def _last_activity(wt: Path) -> float:
    try:
        proc = subprocess.run(["git", "-C", str(wt), "log", "-1", "--format=%ct", "HEAD"],
                              capture_output=True, text=True, check=False)
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return float(proc.stdout.strip())
    except OSError:
        pass
    target = wt / "target"
    try:
        return target.stat().st_mtime if target.exists() else 0.0
    except OSError:
        return 0.0


def _process_cwd(process: Path) -> Path | None:
    try:
        return Path(os.readlink(process / "cwd"))
    except OSError:
        return None


def _live_worktrees(paths: list[str]) -> set[str]:
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return set()
    occupied = {
        directory
        for process in proc_dir.iterdir()
        if process.name.isdigit() and (cwd := _process_cwd(process)) is not None
        for directory in (cwd, *cwd.parents)
    }
    return {raw for raw in paths if Path(raw) in occupied}


def _table(report: dict) -> str:
    measured = report["measured"]
    decision = report["ceiling_decision"]
    lines = [
        "build-output report (per-worktree target/, shared cache counted once)",
        f"{'target_bytes':>12}  path",
    ]
    lines.extend(f"{int(row['target_bytes']):>12}  {row['path']}" for row in measured["worktrees"])
    lines.append(f"shared_cache_bytes={measured['shared_cache_bytes']} "
                 f"total_accounted={measured['total_accounted']} "
                 f"ceiling_bytes={report['ceiling_bytes']}")
    lines.append(f"band={decision['level']} free_bytes={decision['free_bytes']} "
                 f"would_refuse={decision['would_refuse']} refused={decision['refused']} "
                 f"throttle_divisor={decision['throttle_divisor']}")
    lines.extend(
        f"evict-candidate {item['target_bytes']:>12}  {item['path']} [{item['why']}]"
        for item in report["eviction_plan"]
    )
    lines.extend(
        f"evict {result['status']} freed={result['freed_bytes']}  {result['path']}"
        for result in report.get("evictions") or []
    )
    return "\n".join(lines)


def _eviction_entry(raw: str, by_path: dict, live: set[str]) -> dict:
    resolved = str(Path(raw).resolve())
    row = by_path.get(resolved) or by_path.get(raw) or {}
    running = raw in live or resolved in live
    return {
        "path": raw,
        "target_bytes": int(row.get("target_bytes") or 0),
        "last_activity": _last_activity(Path(raw)),
        "running_build": running,
        "state": "running" if running else "idle",
    }


def add_args(p):
    p.add_argument("--repo", dest="root", default=argparse.SUPPRESS, help="alias of --root")
    p.add_argument("--evict", action="store_true",
                   help="operator approval for build output only: execute the advisory plan")
    p.add_argument("--ceiling-gib", type=float, default=None, metavar="GIB",
                   help="build-output ceiling in GiB (default SWARM_BUILD_CEILING_GIB or 20)")
    p.add_argument("--worktree", dest="worktree", action="append", default=[], metavar="PATH",
                   help="worktree to measure (repeatable); default: git worktrees of --root")
    p.add_argument("--shared-cache", dest="shared_cache", default=None, metavar="PATH",
                   help="shared cache dir counted once (default ~/.cargo if it exists)")


def run(args, ctx) -> dict:
    ceiling_gib = args.ceiling_gib if getattr(args, "ceiling_gib", None) is not None else _ceiling_gib_from_env()
    if ceiling_gib is None or not ceiling_gib > 0:
        raise SwarmError(ErrorCode.E_INPUT, f"--ceiling-gib must be > 0, got {ceiling_gib!r}")
    ceiling_bytes = int(ceiling_gib * BYTES_PER_GIB)
    evict = bool(getattr(args, "evict", False))

    if ctx.dry_run:
        report = _sample()
        report["ceiling_bytes"] = ceiling_bytes
        entries_sample = [
            {"path": "/tmp/worktrees/old", "target_bytes": 4096,
             "last_activity": 1_700_000_000, "running_build": False, "state": "idle"},
            {"path": "/tmp/worktrees/fresh", "target_bytes": 1024,
             "last_activity": 1_760_000_000, "running_build": False, "state": "idle"},
        ]
        report["eviction_plan"] = eviction_plan(entries_sample, ceiling_bytes)
        report["eviction_advisory"] = report["eviction_plan"]
        if evict:
            report["evictions"] = [{"path": item["path"], "freed_bytes": 0,
                                     "status": "dry-run", "removed": False}
                                    for item in report["eviction_plan"]]
        return {"status": "ok", "source": "dry-run", "dry_run": True,
                "report": report, "total_accounted": report["total_accounted"],
                "ceiling_decision": report["ceiling_decision"],
                "eviction_plan": report["eviction_plan"],
                "summary": _table(report)}

    root = ctx.root
    paths = _worktree_paths(root, list(getattr(args, "worktree", None) or []))
    shared_cache = getattr(args, "shared_cache", None)
    measured = measure_build_output(paths, shared_cache=shared_cache)
    usage = shutil.disk_usage(root)
    decision = ceiling_decision(usage.free, usage.total, enforce=_enforce_from_env())
    live = _live_worktrees(paths)
    by_path = {row["path"]: row for row in measured["worktrees"]}
    entries = [_eviction_entry(raw, by_path, live) for raw in paths]
    plan = eviction_plan(entries, ceiling_bytes)
    report: dict = {
        "measured": measured,
        "worktrees": measured["worktrees"],
        "shared_cache_bytes": measured["shared_cache_bytes"],
        "total_accounted": measured["total_accounted"],
        "total_accounted_bytes": measured["total_accounted_bytes"],
        "ceiling_bytes": ceiling_bytes,
        "ceiling": decision,
        "ceiling_decision": decision,
        "eviction_plan": plan,
        "eviction_advisory": plan,
        "generated_at": int(time.time()),
    }
    evictions = None
    if evict:
        evictions = execute_eviction(plan)
        report["evictions"] = evictions

        def record_removal(removal: dict) -> None:
            runlog_emit("build.eviction",
                        {"path": removal["path"], "freed_bytes": removal["freed_bytes"],
                         "status": removal["status"]},
                        source=f"{ctx.agent_id}@swarm_build",
                        correlation_id=ctx.correlation_id, task_id=ctx.task_id,
                        root=root, tee=False)

        kernel.each(record_removal, (item for item in evictions if item.get("status") == "removed"))
    runlog_emit("build.report", report,
                source=f"{ctx.agent_id}@swarm_build",
                correlation_id=ctx.correlation_id, task_id=ctx.task_id,
                root=root, tee=False)
    result = {"status": "ok", "source": "git-worktree-list", "dry_run": False,
              "repo": str(root), "report": report,
              "total_accounted": measured["total_accounted"],
              "ceiling_decision": decision, "eviction_plan": plan,
              "summary": _table(report)}
    if evictions is not None:
        result["evictions"] = evictions
    return result


if __name__ == "__main__":
    sys.exit(AgentScript("A11", "swarm_build", run, description=__doc__, add_args=add_args).main())
