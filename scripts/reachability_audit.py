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
    modules: dict[str, Path] = {}
    for path in sorted(swarm_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        name = module_name(path, root)
        if name is not None:
            modules[name] = path
    return modules


def imports_of(path: Path, known: set[str], current_module: str | None = None) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return set()
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name.startswith("swarm.") and name in known:
                    found.add(name)
                elif name == "swarm":
                    continue
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level >= 1 and current_module is not None:
                parts = current_module.split(".")
                drop = node.level
                package = parts[: max(0, len(parts) - drop)]
                base = ".".join(part for part in [*package, module] if part)
            else:
                base = module
            if base.startswith("swarm"):
                if base in known:
                    found.add(base)
                for alias in node.names:
                    candidate = f"{base}.{alias.name}" if base else alias.name
                    if candidate in known:
                        found.add(candidate)
            elif base == "swarm":
                for alias in node.names:
                    candidate = f"swarm.{alias.name}"
                    if candidate in known:
                        found.add(candidate)
    return found


def _registry_handler_modules(root: Path) -> list[str]:
    out: list[str] = []
    registry_dir = root / "registry"
    if not registry_dir.is_dir():
        return out
    for path in sorted(registry_dir.rglob("*.tools.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            entries: list[Any] = []
            for value in data.values():
                if isinstance(value, list):
                    entries.extend(value)
                elif isinstance(value, dict):
                    entries.append(value)
        elif isinstance(data, list):
            entries = data
        else:
            entries = []
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("handler"), str):
                module = entry["handler"].split(":", 1)[0].strip()
                if module:
                    out.append(module)
    return sorted(set(out))


def audit_reachability(root: Path) -> dict[str, Any]:
    modules = discover_modules(root)
    known = set(modules)
    edges: dict[str, set[str]] = {
        name: imports_of(path, known, name) for name, path in modules.items()
    }
    entry_files = sorted((root / "scripts").glob("*.py")) if (root / "scripts").is_dir() else []
    entrypoints: list[str] = []
    roots: set[str] = set()
    for script in entry_files:
        entrypoints.append(script.relative_to(root).as_posix())
        for dep in imports_of(script, known, None):
            roots.add(dep)
    for handler in _registry_handler_modules(root):
        if handler in known:
            entrypoints.append(f"registry:{handler}")
            roots.add(handler)
    reachable: set[str] = set()
    stack = sorted(roots)
    while stack:
        current = stack.pop()
        if current in reachable:
            continue
        reachable.add(current)
        for dep in sorted(edges.get(current, set())):
            if dep not in reachable:
                stack.append(dep)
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
