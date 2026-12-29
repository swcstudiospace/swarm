#!/usr/bin/env python3
"""orch_scorecard_v2 — scorecard v2, programme publication, closeout (E18).

Computes the five v2 metrics per project from each project's swarm
workspace evidence (see swarm/scorecard_v2.py), publishes the scorecard
document as the programme record (--out-dir: scorecard-v2.json +
scorecard-v2.md), and — with --graph pointing at a graph document —
generates the programme closeout from the compiled graph + scorecard
(closeout.json + closeout.md in the same --out-dir). Read-only against
the evidence workspaces; the only writes are the --out-dir records.
Metrics the evidence cannot support are published with their honest
status (not-yet-instrumented / blocked-by-E8 / no-evidence), never as
fabricated numbers.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from swarm.graph_compiler import compile_graph  # noqa: E402
from swarm.scorecard_v2 import compute_scorecard_v2, generate_closeout, publish_scorecard, write_closeout  # noqa: E402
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
    p.add_argument("--programme", default="", help="programme label for the closeout report")
    p.add_argument("--out-dir", default="", help="publish the scorecard (and closeout) records into this directory")
    p.add_argument("--graph", default="", help="graph document JSON to compile for the closeout report")
    p.add_argument("--tree-hash", default="", help="git tree hash for the closeout hashes")
    p.add_argument("--ci-verdict-hash", default="", help="CI verdict hash for the closeout hashes")


def run(args: argparse.Namespace, ctx: Any) -> dict[str, Any]:
    if ctx.dry_run:
        return {
            "status": "ok",
            "projects": [str(spec).partition("=")[0] for spec in args.workspace],
            "summary": "dry-run: would compute scorecard v2 for the given workspaces",
        }
    # a spec without "=" partitions to an empty path, so the emptiness check below covers it
    workspaces: list[tuple[str, str]] = [
        (project.strip(), path.strip()) for project, _, path in (str(spec).partition("=") for spec in args.workspace)
    ]
    invalid = next((i for i, pair in enumerate(workspaces) if not all(pair)), None)
    if invalid is not None:
        return {"status": "error", "summary": f"--workspace must be PROJECT=PATH, got {args.workspace[invalid]!r}"}
    if not workspaces:
        return {"status": "error", "summary": "at least one --workspace PROJECT=PATH is required"}
    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    document = compute_scorecard_v2(workspaces, milestone=args.milestone, generated_at=generated_at)
    result: dict[str, Any] = {"status": "ok", "scorecard": document}

    def project_line(row: dict[str, Any]) -> str:
        parts = [f"{name} {metric['value']} ({metric['status']}, n={metric['n']})" for name, metric in row["metrics"].items()]
        return f"{row['project']}: " + ", ".join(parts)

    lines = [project_line(row) for row in document["projects"]]
    if args.out_dir:
        result["publication"] = publish_scorecard(document, args.out_dir)
        lines.append(f"published -> {result['publication']['json_path']} (digest {result['publication']['digest']})")
        if args.graph:
            try:
                graph_doc = json.loads(Path(args.graph).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return {"status": "error", "summary": f"--graph is not readable JSON: {exc}"}
            closeout = generate_closeout(
                programme=args.programme or "unspecified programme",
                milestone=args.milestone,
                graph=compile_graph(graph_doc, origin="orch_scorecard_v2"),
                scorecard=document,
                tree_hash=args.tree_hash,
                ci_verdict_hash=args.ci_verdict_hash,
                generated_at=generated_at,
            )
            result["closeout"] = write_closeout(closeout, args.out_dir)
            lines.append(f"closeout -> {result['closeout']['json_path']} (digest {result['closeout']['digest']})")
    result["summary"] = f"scorecard v2 for {args.milestone or 'unspecified milestone'}: " + "; ".join(lines)
    return result


if __name__ == "__main__":
    AgentScript("A01", "orch_scorecard_v2", run, description=__doc__, add_args=add_args).main()
