#!/usr/bin/env python3
"""Fail when the gsd_engine binary is missing, unusable or stale.

The Rust legs of the suite (parity, key and scheduler tests) need the
gsd_engine binary present and fresh; without it they skip or fail
confusingly instead of the gate failing clearly. This check resolves the
binary the way CI builds it and exits 1 with a check_engine_binary: ...
message naming what is wrong and the rebuild command, mirroring
scripts/ci_rust_toolchain.sh (prefixed stderr messages, fail-fast, no
retries).

Binary resolution order: --bin, then GSD_ENGINE_BIN, then
target/release/gsd_engine (the selector's RELEASE_BINARY), then
target/debug/gsd_engine (the debug build the parity gate makes). A
candidate that exists but is not executable fails; resolution stops at
the first candidate that exists, so a stray non-executable file is
reported, not silently skipped for the next path.

Freshness is the CI rule its comment states ("a missing binary or one
older than the Rust sources FAILS"): the binary is stale when its mtime
is older than the newest Rust source (*.rs) or Cargo.toml under crates/.
No crates found degrades to the presence/executable checks only (never a
fabricated pass/fail about freshness).

Usage: python3 scripts/check_engine_binary.py [--bin PATH] [--root DIR].
Exit 0 (status ok) is present, executable and fresh; exit 1 (status fail)
is missing/unusable/stale, including the rebuild command; exit 2 is usage
(argparse). Complies with the shared script contract (AgentScript):
--dry-run prints deterministic canned output without side effects.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import AgentScript, Ctx  # noqa: E402


def _resolve(root: Path, explicit: str | None) -> Path:
    candidates = (
        [Path(explicit)] if explicit else []
        or ([Path(os.environ["GSD_ENGINE_BIN"])] if os.environ.get("GSD_ENGINE_BIN") else [])
        or [root / "target" / "release" / "gsd_engine", root / "target" / "debug" / "gsd_engine"]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0] if candidates else root / "target" / "release" / "gsd_engine"


def _newest_rust_source(root: Path) -> tuple[Path, float] | None:
    crates = root / "crates"
    found: list[Path] = []
    if crates.is_dir():
        found = [path for path in crates.rglob("*") if path.is_file() and (path.suffix == ".rs" or path.name == "Cargo.toml")]
    if not found:
        return None
    newest = max(found, key=lambda path: path.stat().st_mtime)
    return newest, newest.stat().st_mtime


def run(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    if ctx.dry_run:
        return {"status": "ok", "present": True, "executable": True, "fresh": True, "binary": None, "dry_run": True}
    explicit = getattr(args, "bin", None)
    root = ctx.root
    binary = _resolve(root, explicit)
    if not binary.is_file():
        return {"status": "fail", "binary": str(binary), "message": (
            f"check_engine_binary: gsd_engine binary is missing: {binary}; rebuild with: "
            f"cargo build -p gsd-adapter --bin gsd_engine --locked")}
    if not os.access(binary, os.X_OK):
        return {"status": "fail", "binary": str(binary), "message": (
            f"check_engine_binary: gsd_engine binary is not executable: {binary}")}
    newest = _newest_rust_source(root)
    if newest is not None and binary.stat().st_mtime < newest[1]:
        return {"status": "fail", "binary": str(binary), "message": (
            f"check_engine_binary: gsd_engine binary is stale: {binary} is older than Rust source {newest[0]}; "
            f"rebuild with: cargo build -p gsd-adapter --bin gsd_engine --locked")}
    return {"status": "ok", "binary": str(binary), "present": True, "executable": True, "fresh": True,
            "stale_check": ("degraded-presence-only" if newest is None else "checked")}

def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bin", dest="bin", default=None,
                        help="path of the gsd_engine binary to check (overrides GSD_ENGINE_BIN)")


if __name__ == "__main__":
    sys.exit(AgentScript("A11", "check_engine_binary", run, description=__doc__, add_args=add_args).main())
