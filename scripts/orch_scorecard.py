#!/usr/bin/env python3
"""orch_scorecard — the Graph Engineering scorecard (SW-10).

Computes the five scorecard metrics per project from each project's
swarm workspace evidence (see swarm/scorecard.py) and writes the
scorecard document for one milestone. Read-only against the evidence
workspaces; the only write is the --out document. With --tree-hash
and --ci-verdict-hash, the document gains this repo's F5 train-format
closeout block (swarm/scorecard.py::closeout_hash).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from swarm.scorecard import closeout_hash, compute_scorecard  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402


def add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--workspace",
        action="append",
        default=[],
        metavar="PROJECT=PATH",
        help="evidence workspace (repeatable): a project name and the repo root holding its .swarm dir",
    )
    p.add_argument("--milestone", default="", help="milestone label the scorecard is published for")
    p.add_argument("--out", default="", help="write the scorecard JSON document here")
    p.add_argument("--tree-hash", default="", help="git tree hash for the F5 closeout block")
    p.add_argument("--ci-verdict-hash", default="", help="CI verdict hash for the F5 closeout block")


def _summary_line(row: dict[str, Any]) -> str:
    metrics = row["metrics"]
    return (
        f"{row['project']}: loop-back {metrics['loop_back_rate']['value']} "
        f"(n={metrics['loop_back_rate']['n']}), first-pass {metrics['first_pass_gate_rate']['value']} "
        f"(n={metrics['first_pass_gate_rate']['n']}), trace {metrics['trace_completeness']['value']} "
        f"(n={metrics['trace_completeness']['n']}), makespan-err {metrics['makespan_prediction_error']['value']} "
        f"(n={metrics['makespan_prediction_error']['n']}), foreign {metrics['foreign_node_success_rate']['value']} "
        f"(n={metrics['foreign_node_success_rate']['n']})"
    )


def run(args: argparse.Namespace, ctx: Any) -> dict[str, Any]:
    if ctx.dry_run:
        return {
            "status": "ok",
            "projects": [str(spec).partition("=")[0] for spec in args.workspace],
            "summary": "dry-run: would compute the scorecard for the given workspaces",
        }
    parts = [str(spec).partition("=") for spec in args.workspace]
    malformed = next(
        (i for i, (project, sep, path) in enumerate(parts) if not sep or not project.strip() or not path.strip()), None
    )
    if malformed is not None:
        return {"status": "error", "summary": f"--workspace must be PROJECT=PATH, got {args.workspace[malformed]!r}"}
    workspaces = [(project.strip(), path.strip()) for project, _, path in parts]
    if not workspaces:
        return {"status": "error", "summary": "at least one --workspace PROJECT=PATH is required"}
    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    document = compute_scorecard(workspaces, milestone=args.milestone, generated_at=generated_at)
    if args.tree_hash and args.ci_verdict_hash:
        document["closeout"] = {
            "project": "swarm",
            "milestone": args.milestone,
            "tree_hash": args.tree_hash,
            "ci_verdict_hash": args.ci_verdict_hash,
            "closeout_hash": closeout_hash("swarm", args.milestone, args.tree_hash, args.ci_verdict_hash),
        }
    if args.out:
        Path(args.out).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "status": "ok",
        "scorecard": document,
        "summary": f"scorecard for {args.milestone or 'unspecified milestone'}: "
        + "; ".join(map(_summary_line, document["projects"])),
    }


if __name__ == "__main__":
    AgentScript("A01", "orch_scorecard", run, description=__doc__, add_args=add_args).main()
