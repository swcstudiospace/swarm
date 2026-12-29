#!/usr/bin/env python3
"""Regenerate .planning/STATE.md as a projection of git truth + the program record.

The enhancement program record is ``docs/design/program-fabric.md`` when
present (read-only; its ``W<n>`` / ``Phase <n>`` tokens extend the program),
else the brief's W list: ``W1``..``W8`` plus ``Phase 1``..``Phase 10``.
Current states are derived from ``git log`` merged-PR titles
(``Merge pull request ...``): an item is ``merged`` when its token appears
in such a title, else ``open``. Nothing else decides a state — the
projection is regenerated, never hand-edited.

``--out PATH`` writes the regenerated STATE.md; ``--check`` compares the
existing file against the projection and fails (status ``fail``, exit 1) on
drift, writing nothing. On every run the scorecard stub is printed (and
included in the result): the operator fills it from evidence — W1
prediction error from the ``wave.predicted`` runlog records, W7 delta from
``recall.compare``, stall count from the telemetry ``stall_verdict`` tally.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.atomic_file import write_text_atomic  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.script_base import AgentScript, Ctx  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

PROGRAM_DOC = Path("docs/design/program-fabric.md")
DEFAULT_OUT = Path(".planning/STATE.md")

_W_TOKEN = re.compile(r"\b(?:wave|w)[- ]?(\d+)", re.IGNORECASE)
_PHASE_TOKEN = re.compile(r"\bphase[- ]?(\d+)", re.IGNORECASE)

SCORECARD_STUB = """## Scorecard (operator fills from evidence)

| Metric | Source | Value |
|---|---|---|
| W1 prediction error | `wave.predicted` runlog records | TODO(oper) |
| W7 delta | `recall.compare` | TODO(oper) |
| Stall count | telemetry `stall_verdict` tally | TODO(oper) |
"""

_MERGED_TITLE = re.compile(r"^Merge pull request\b")


def _program_items(root: Path) -> tuple[list[str], list[str]]:
    """(W ids, Phase ids) from the program doc, unioned with the brief defaults."""
    w_ids = {f"W{n}" for n in range(1, 9)}
    phase_ids = {f"Phase {n}" for n in range(1, 11)}
    doc = root / PROGRAM_DOC
    if doc.is_file():
        text = doc.read_text(encoding="utf-8")
        w_ids |= {f"W{m.group(1)}" for m in _W_TOKEN.finditer(text)}
        phase_ids |= {f"Phase {m.group(1)}" for m in _PHASE_TOKEN.finditer(text)}
    return sorted(w_ids, key=lambda s: int(s[1:])), sorted(phase_ids, key=lambda s: int(s.split()[1]))


def _merged_titles(root: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "log", "--merges", "--format=%s"],
            cwd=root, capture_output=True, text=True, timeout=120, check=False,
        )
    except FileNotFoundError as exc:
        raise SwarmError(ErrorCode.E_DEP, f"gen_state: git is required: {exc}") from exc
    if proc.returncode != 0:
        raise SwarmError(ErrorCode.E_DEP, f"gen_state: git log failed: {proc.stderr.strip()[:200]}")
    return [line.strip() for line in proc.stdout.splitlines() if _MERGED_TITLE.match(line.strip())]


def _head_sha(root: Path) -> str:
    proc = subprocess.run(
        ["git", "log", "-1", "--format=%H"],
        cwd=root, capture_output=True, text=True, timeout=60, check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _tokens_in(title: str) -> set[str]:
    tokens = {f"W{m.group(1)}" for m in _W_TOKEN.finditer(title)}
    tokens |= {f"Phase {m.group(1)}" for m in _PHASE_TOKEN.finditer(title)}
    return tokens


def project(root: Path) -> dict[str, Any]:
    """The projection: program items with their state from the merge record."""
    w_ids, phase_ids = _program_items(root)
    titles = _merged_titles(root)
    merged_tokens: set[str] = set()

    def visit_title(title: str) -> None:
        nonlocal merged_tokens
        merged_tokens |= _tokens_in(title)

    kernel.each(visit_title, titles)
    states = {item: ("merged" if item in merged_tokens else "open") for item in w_ids + phase_ids}
    return {
        "states": states,
        "w_ids": w_ids,
        "phase_ids": phase_ids,
        "head": _head_sha(root),
        "merge_count": len(titles),
        "program_source": None,
    }


def _program_source(root: Path) -> str:
    return str(PROGRAM_DOC) if (root / PROGRAM_DOC).is_file() else "brief W list (W1..W8, Phase 1..10)"


def render_state(root: Path) -> dict[str, Any]:
    """Full projection: states plus the deterministic STATE.md text."""
    proj = project(root)
    proj["program_source"] = _program_source(root)
    rows = "\n".join(f"| {item} | {proj['states'][item]} |" for item in proj["w_ids"] + proj["phase_ids"])
    text = (
        "---\n"
        'gsd_state_version: "1.0"\n'
        "generated_by: scripts/gen_state.py (projection — do not hand-edit; regenerate)\n"
        f"program_source: {proj['program_source']}\n"
        f"state_head: {proj['head']}\n"
        "---\n\n"
        "# Project State (generated)\n\n"
        "Projection of git truth (merged-PR titles) + the enhancement program record.\n\n"
        "## Program states\n\n"
        "| Item | State |\n|---|---|\n"
        f"{rows}\n\n"
        f"{SCORECARD_STUB}"
    )
    proj["text"] = text
    return proj


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    root = ctx.root
    out = Path(args.out) if args.out else root / DEFAULT_OUT
    proj = render_state(root)
    result: dict[str, Any] = {
        "out": str(out),
        "head": proj["head"],
        "merge_count": proj["merge_count"],
        "program_source": proj["program_source"],
        "states": proj["states"],
        "scorecard_stub": SCORECARD_STUB,
        "drift": False,
        "written": False,
        "status": "ok",
    }
    if args.check:
        current = out.read_text(encoding="utf-8") if out.is_file() else None
        result["drift"] = current != proj["text"]
        if result["drift"]:
            result["status"] = "fail"
    else:
        if not ctx.dry_run:
            write_text_atomic(out, proj["text"], encoding="utf-8")
            result["written"] = True
    if not getattr(args, "json", False):
        print(SCORECARD_STUB)
    return result


def _add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", help=f"STATE.md to write (default: {DEFAULT_OUT})")
    parser.add_argument("--check", action="store_true", help="fail on drift, write nothing")


if __name__ == "__main__":
    AgentScript("A05", "gen_state", run, description="Regenerate .planning/STATE.md from git + program record", add_args=_add_args).main()
