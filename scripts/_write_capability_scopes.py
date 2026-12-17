#!/usr/bin/env python3
"""Write or check the compact capability scope catalog at docs/capability-scopes.json."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm.capability_scopes import build_tool_scope_catalog, render_scope_catalog  # noqa: E402

TARGET = Path("docs/capability-scopes.json")


def target_path(root: Path) -> Path:
    return root / TARGET


def check_files(rendered: str, target: Path) -> list[str]:
    try:
        current = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"capability-scopes: cannot read {target}: {exc}"]
    if current != rendered:
        return [f"capability-scopes: {target} is stale; rerun scripts/_write_capability_scopes.py"]
    return []


def check_catalog(root: Path) -> list[str]:
    return check_files(render_scope_catalog(build_tool_scope_catalog()), target_path(root))


def write_catalog(root: Path) -> Path:
    rendered = render_scope_catalog(build_tool_scope_catalog())
    target = target_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if args.check:
        problems = check_catalog(ROOT)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        print("capability-scopes: up-to-date")
        return 0
    target = write_catalog(ROOT)
    print(f"capability-scopes: wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
