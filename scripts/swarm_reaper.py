#!/usr/bin/env python3
"""A01 — worktree reaper report, plus opt-in per-path reaping.

Default is report-only: this script never deletes a worktree, a branch,
or any file in a probed worktree. Each ``--reap-path PATH`` occurrence
is the operator's per-entry approval for exactly that path; only then
does :func:`reap_eligible` re-verify and remove those paths. It writes
the registry projection under the swarm state dir and appends its
report to the local run log.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.runlog import emit as runlog_emit  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402
from swarm.worktree_reaper import (  # noqa: E402
    IDLE_THRESHOLD_SECS,
    build_registry,
    build_report,
    probe_worktrees,
    reap_eligible,
    registry_path,
)

_SAMPLE_NOW = 1_760_000_000


def _sample() -> dict:
    """Deterministic canned report for --dry-run (no files read or written)."""
    entries = [
        {"path": "/tmp/worktrees/old-merged", "repo": "/tmp/repo", "branch": "done",
         "head": "a" * 40, "clean_tracked": True, "untracked": ["scratch.txt"],
         "merged": True, "pushed": False, "live_cwd": False,
         "last_activity_epoch": _SAMPLE_NOW - 30 * 24 * 3600, "size_bytes": 4096, "size_errors": 0},
        {"path": "/tmp/worktrees/fresh-wip", "repo": "/tmp/repo", "branch": "wip",
         "head": "b" * 40, "clean_tracked": False, "untracked": [],
         "merged": False, "pushed": False, "live_cwd": False,
         "last_activity_epoch": _SAMPLE_NOW - 3600, "size_bytes": 1024, "size_errors": 0},
    ]
    return build_report(entries, _SAMPLE_NOW)


def _entry_line(e: dict) -> str:
    reasons = ", ".join(e.get("reasons") or []) or "eligible"
    return f"{e['decision']:<9} {int(e.get('size_bytes') or 0):>10}  {e.get('path')} [{reasons}]"


def _reap_line(r: dict) -> str:
    reason = r.get("reason") or "removed"
    return f"removed={bool(r.get('removed'))} {r.get('path')} [{reason}]"


def _table(report: dict) -> str:
    lines = [
        f"worktree reaper report (DRY-RUN ONLY, idle threshold {report['idle_threshold_secs']}s)",
        f"{'decision':<9} {'size_bytes':>10}  path [reasons]",
    ]

    lines.extend(map(_entry_line, report["entries"]))
    lines.append(f"eligible={report['eligible_count']} hold={report['held_count']} "
                 f"eligible_bytes={report['eligible_bytes']}")
    return "\n".join(lines)


def _summary(report: dict, reap_results) -> str:
    base = _table(report)
    if reap_results is None:
        return base
    return "\n".join([base, "reap:", *map(_reap_line, reap_results)])


def add_args(p):
    p.add_argument("--repo", dest="root", default=argparse.SUPPRESS, help="alias of --root")
    p.add_argument("--idle-threshold-secs", type=int, default=IDLE_THRESHOLD_SECS, metavar="N",
                   help="idle seconds before a clean merged/pushed worktree is eligible (default 7d)")
    p.add_argument("--reap-path", dest="reap_path", action="append", default=[], metavar="PATH",
                   help="per-entry approval: reap exactly this path (repeatable); absent = report-only")


def run(args, ctx) -> dict:
    reap_paths = list(getattr(args, "reap_path", None) or [])
    if ctx.dry_run:
        report = _sample()
        if not reap_paths:
            return {"status": "ok", "source": "dry-run", "dry_run": True,
                    "report": report, "registry_path": None, "summary": _table(report)}
        reap_results = [{"path": str(Path(p).resolve()), "removed": False, "reason": "dry-run"}
                        for p in reap_paths]
        return {"status": "ok", "source": "dry-run", "dry_run": True,
                "report": report, "registry_path": None,
                "reap_results": reap_results, "summary": _summary(report, reap_results)}
    repo = ctx.root
    now = int(time.time())
    report = build_report(probe_worktrees(repo, now=now), now,
                          idle_threshold_secs=args.idle_threshold_secs)
    registry = build_registry(repo, report["entries"], now=now,
                              idle_threshold_secs=args.idle_threshold_secs)
    reap_results = (reap_eligible(repo, reap_paths, now=now,
                                  idle_threshold_secs=args.idle_threshold_secs)
                    if reap_paths else None)
    reg_path = str(registry_path(repo))
    payload = {"report": report, "registry_path": reg_path, "registry": registry}
    if reap_results is not None:
        payload["reap_results"] = reap_results
    runlog_emit("worktree.reaper.report",
                payload,
                source=f"{ctx.agent_id}@swarm_reaper",
                correlation_id=ctx.correlation_id, task_id=ctx.task_id,
                root=repo, tee=False)
    result = {"status": "ok", "source": "git-worktree-list", "dry_run": True,
              "repo": str(repo), "report": report, "registry": registry,
              "registry_path": reg_path, "summary": _summary(report, reap_results)}
    if reap_results is not None:
        result["dry_run"] = False
        result["reap_results"] = reap_results
    return result


if __name__ == "__main__":
    sys.exit(AgentScript("A01", "swarm_reaper", run, description=__doc__, add_args=add_args).main())
