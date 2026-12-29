#!/usr/bin/env python3
"""Reachability audit (Wave 22): every swarm module reachable from a documented entrypoint.

Entrypoints are all `scripts/*.py` files plus the registry handler modules referenced by
`registry/**/*.tools.json`. Orphans are flagged with their paths, never deleted.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from collections import deque
from collections.abc import Iterable
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "swarm.reachability-audit.v1"


def module_name(path: Path, root: Path) -> str | None:
    rel = path.relative_to(root)
    if len(rel.parts) < 2 or rel.parts[0] != "swarm":
        return None
    if path.name == "__init__.py":
        return None
    parts = list(rel.with_suffix("").parts)
    return ".".join(parts)


def discover_modules(root: Path) -> dict[str, Path]:
    swarm_dir = root / "swarm"
    if not swarm_dir.is_dir():
        return {}
    return {
        name: path
        for path in sorted(swarm_dir.rglob("*.py"))
        if "__pycache__" not in path.parts and (name := module_name(path, root)) is not None
    }


def _imported_names(node: ast.AST, current_module: str | None) -> Iterable[str]:
    """The dotted names one AST node may import from the swarm package."""
    if isinstance(node, ast.Import):
        return (alias.name for alias in node.names if alias.name.startswith("swarm."))
    if not isinstance(node, ast.ImportFrom):
        return ()
    base = node.module or ""
    if node.level >= 1 and current_module is not None:
        parts = current_module.split(".")
        package = parts[: max(0, len(parts) - node.level)]
        base = ".".join(part for part in [*package, base] if part)
    if not base.startswith("swarm"):
        return ()
    return (base, *(f"{base}.{alias.name}" for alias in node.names))


def imports_of(path: Path, known: set[str], current_module: str | None = None) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return set()
    return {name for node in ast.walk(tree) for name in _imported_names(node, current_module) if name in known}


def _handler_modules(path: Path) -> list[str]:
    """The handler module of every tool entry in one registry file; none when it is unreadable or not JSON."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries: list[Any] = []
    if isinstance(data, dict):
        entries = [
            entry
            for value in data.values()
            for entry in (value if isinstance(value, list) else [value] if isinstance(value, dict) else [])
        ]
    elif isinstance(data, list):
        entries = data
    return [
        module
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("handler"), str)
        if (module := entry["handler"].split(":", 1)[0].strip())
    ]


def _registry_handler_modules(root: Path) -> list[str]:
    registry_dir = root / "registry"
    if not registry_dir.is_dir():
        return []
    return sorted({module for path in sorted(registry_dir.rglob("*.tools.json")) for module in _handler_modules(path)})


def audit_reachability(root: Path) -> dict[str, Any]:
    modules = discover_modules(root)
    known = set(modules)
    edges: dict[str, set[str]] = {
        name: imports_of(path, known, name) for name, path in modules.items()
    }
    entry_files = sorted((root / "scripts").glob("*.py")) if (root / "scripts").is_dir() else []
    entrypoints = [script.relative_to(root).as_posix() for script in entry_files]
    roots = {dep for script in entry_files for dep in imports_of(script, known)}
    handlers = [handler for handler in _registry_handler_modules(root) if handler in known]
    entrypoints.extend(f"registry:{handler}" for handler in handlers)
    roots.update(handlers)
    reachable = set(roots)
    queue = list(roots)

    def follow(name: str) -> None:
        found = edges.get(name, set()) - reachable
        reachable.update(found)
        queue.extend(found)

    deque(map(follow, queue), maxlen=0)  # breadth first: the queue grows while it is walked
    orphans = [
        {"module": name, "path": modules[name].relative_to(root).as_posix()}
        for name in sorted(known - reachable)
    ]
    return {
        "schema": SCHEMA,
        "entrypoints": sorted(set(entrypoints)),
        "module_count": len(modules),
        "reachable": sorted(reachable),
        "orphans": orphans,
        "orphan_count": len(orphans),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--write", type=Path, default=None, help="write JSON report to this path")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        print(json.dumps({"status": "ok", "dry_run": True, "agent": "A01", "script": "reachability_audit",
                          "summary": "dry-run: reachability_audit would report reachable modules and orphans"},
                         sort_keys=True))
        return 0
    report = audit_reachability(args.root.resolve())
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.write is not None:
        args.write.parent.mkdir(parents=True, exist_ok=True)
        args.write.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
