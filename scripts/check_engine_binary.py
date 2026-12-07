#!/usr/bin/env python3
"""Fail when the ``gsd_engine`` binary is missing, unusable or stale.

The Rust legs of the suite (parity, key and scheduler tests) need the
``gsd_engine`` binary present and fresh; without it they skip or fail
confusingly instead of the gate failing clearly. This check resolves the
binary the way CI builds it and exits 1 with a ``check_engine_binary: ...``
message naming what is wrong and the rebuild command, mirroring
``scripts/ci_rust_toolchain.sh`` (prefixed stderr messages, fail-fast, no
retries).

Binary resolution order: ``--bin``, then ``$GSD_ENGINE_BIN``, then
``<root>/target/release/gsd_engine`` (the selector's ``RELEASE_BINARY``),
then ``<root>/target/debug/gsd_engine`` (the debug build the parity gate
makes). A candidate that exists but is not executable fails; resolution
stops at the first candidate that exists (``not is_file``), so a stray
non-executable file is reported, not silently skipped for the next path.

Freshness is the CI rule its comment states ("a missing binary or one older
than the Rust sources FAILS"): the binary is stale when its mtime is older
than the newest Rust source (``*.rs``) or ``Cargo.toml`` under
``<root>/crates/``. No crates found degrades to the presence/executable
checks only (never a fabricated pass/fail about freshness).

Usage: ``python3 scripts/check_engine_binary.py [--bin PATH] [--root DIR]``.
Exit 0 prints the binary path; exit 1 is missing/unusable/stale; exit 2 is
usage (argparse).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when the gsd_engine binary is missing, unusable or stale.")
    parser.add_argument("--bin", dest="bin", default=None, help="path of the gsd_engine binary to check (overrides GSD_ENGINE_BIN)")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="repository root (default: this script's repo)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    binary = _resolve(root, args.bin)

    if not binary.is_file():
        print(f"check_engine_binary: gsd_engine binary is missing: {binary}; rebuild with: "
              f"cargo build -p gsd-adapter --bin gsd_engine --locked", file=sys.stderr)
        return 1
    if not os.access(binary, os.X_OK):
        print(f"check_engine_binary: gsd_engine binary is not executable: {binary}", file=sys.stderr)
        return 1
    newest = _newest_rust_source(root)
    if newest is not None and binary.stat().st_mtime < newest[1]:
        print(f"check_engine_binary: gsd_engine binary is stale: {binary} is older than Rust source {newest[0]}; "
              f"rebuild with: cargo build -p gsd-adapter --bin gsd_engine --locked", file=sys.stderr)
        return 1
    print(str(binary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
