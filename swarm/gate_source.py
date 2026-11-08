"""Explicit, head-pinned gate scans against a worktree with the existing canonical Task Store.

--root stays the session's repository checkout; the trusted SWARM_DIR override is
preserved. No signer, Task Store identity or gate authority is accepted in source flags.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from .errors import ErrorCode, SwarmError
from .paths import swarm_dir

if TYPE_CHECKING:
    from .script_base import Ctx


_GATES = {"qa_gate": "quality", "rev_gate": "review", "sec_gate": "security", "rel_plan": "release"}
_HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def add_source_args(parser) -> None:
    parser.add_argument("--source-root", help="absolute clean worktree to scan; --root remains the canonical Task Store owner")
    parser.add_argument("--expected-head", help="full reviewed commit, required with --source-root; rechecked before signing")


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SwarmError(ErrorCode.E_DEP, "gate source git inspection unavailable") from exc
    if result.returncode:
        raise SwarmError(ErrorCode.E_INPUT, "gate source and owner must be existing git worktrees")
    return result.stdout.strip()


def _common_dir(root: Path) -> Path:
    return (root / _git(root, "rev-parse", "--git-common-dir")).resolve()


def _check_source(source: Path, owner: Path, expected_head: str) -> None:
    if Path(_git(source, "rev-parse", "--show-toplevel")).resolve() != source:
        raise SwarmError(ErrorCode.E_INPUT, "--source-root must name a git worktree root, not a subdirectory")
    if _common_dir(source) != _common_dir(owner):
        raise SwarmError(ErrorCode.E_POLICY, "gate source does not belong to the canonical owner's git repository")
    if _git(source, "rev-parse", "HEAD") != expected_head:
        raise SwarmError(ErrorCode.E_CONTRACT, "gate source HEAD differs from --expected-head; review the current head")
    # Include staged, unstaged and untracked inputs; ignored runner caches are not source inputs.
    if _git(source, "status", "--porcelain", "--untracked-files=all"):
        raise SwarmError(ErrorCode.E_CONTRACT, "gate source is dirty; commit and review the exact source before issuing a gate")


def bind_source(args, ctx: Ctx) -> None:
    """Validate before scanners run, then pin state resolution and switch only the scan root."""
    raw = getattr(args, "source_root", None)
    expected = getattr(args, "expected_head", None)
    if raw is None and expected is None:
        return
    if not isinstance(raw, str) or not Path(raw).is_absolute() or not isinstance(expected, str) or not _HEAD.fullmatch(expected):
        raise SwarmError(ErrorCode.E_INPUT, "--source-root (absolute) and --expected-head (full commit) must be supplied together")
    if ctx.dry_run:
        raise SwarmError(ErrorCode.E_INPUT, "explicit gate source binding requires a real run, not --dry-run")
    owner = Path(_git(ctx.root, "rev-parse", "--show-toplevel")).resolve()
    source = Path(raw).resolve()
    directory = swarm_dir(owner).resolve()
    # Preserve the existing trusted SWARM_DIR convention (including cross-repository controllers).
    # The model supplies neither this directory nor a new Task Store through the source flags.
    if not (directory / "tasks.db").is_file():
        raise SwarmError(ErrorCode.E_POLICY, "explicit gate source requires an existing canonical Task Store")
    _check_source(source, owner, expected)
    if not ctx.task_id or not ctx.correlation_id:
        raise SwarmError(ErrorCode.E_INPUT, "explicit gate source requires --task-id and --correlation-id")
    from .taskstore import TaskStore
    from .verdicts import resolve_targets
    store = TaskStore(root=owner)
    targets = resolve_targets(store, ctx.task_id, gate=_GATES[ctx.script], correlation_id=ctx.correlation_id)
    if not targets:
        raise SwarmError(ErrorCode.E_POLICY, "explicit gate source requires a running gate task with canonical targets")
    os.environ["SWARM_DIR"] = str(directory)
    ctx.gate_source = {"owner_root": str(owner), "source_root": str(source), "expected_head": expected,
                       "task_store": str(directory / "tasks.db")}
    ctx.root = source


def source_evidence(ctx: Ctx) -> dict[str, str] | None:
    """Revalidate immediately before verdict signing/recording; stale input never gets a fresh signed row."""
    binding = getattr(ctx, "gate_source", None)
    if binding is None:
        return None
    if ctx.root != Path(binding["source_root"]) or swarm_dir(ctx.root).resolve() / "tasks.db" != Path(binding["task_store"]):
        raise SwarmError(ErrorCode.E_CONTRACT, "gate source or canonical Task Store identity changed during the run")
    _check_source(ctx.root, Path(binding["owner_root"]), binding["expected_head"])
    return dict(binding)
