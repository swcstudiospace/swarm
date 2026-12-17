#!/usr/bin/env python3
"""Write or check the canonical capability manifest.

Both ``docs/capability-manifest.json`` and ``omp/capability-manifest.json`` are written
byte-identically from ``swarm.capability_manifest``. ``--check`` exits 1 when either is stale.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm.capability_manifest import build_capability_manifest, render_manifest  # noqa: E402

__all__ = ["TARGETS", "check_files", "check_manifest", "main", "write_manifest"]

TARGETS = ("docs/capability-manifest.json", "omp/capability-manifest.json")


def _target_paths(root: Path) -> list[Path]:
    return [root / rel for rel in TARGETS]


def check_files(rendered: str, targets: list[Path]) -> list[str]:
    """Return one stale/read problem per target whose content is not exactly `rendered`."""
    problems: list[str] = []
    for target in targets:
        try:
            current = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"capability-manifest: cannot read {target}: {exc}")
            continue
        if current != rendered:
            problems.append(
                f"capability-manifest: {target} is stale; rerun scripts/_write_capability_manifest.py"
            )
    return problems


def check_manifest(root: Path) -> list[str]:
    """Check both published manifests against a fresh build for `root`."""
    rendered = render_manifest(build_capability_manifest(root))
    return check_files(rendered, _target_paths(root))


def write_manifest(root: Path) -> list[Path]:
    """Write both published manifests byte-identically from a fresh build for `root`."""
    rendered = render_manifest(build_capability_manifest(root))
    written: list[Path] = []
    for target in _target_paths(root):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
        written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify the published manifests are current")
    args = parser.parse_args(argv)
    if args.check:
        problems = check_manifest(ROOT)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        print("capability-manifest: up-to-date")
        return 0
    for target in write_manifest(ROOT):
        print(f"capability-manifest: wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
