"""Compact per-tool required-scopes and limits catalog (kept out of the large runtime manifest).

The runtime capability manifest (`docs/capability-manifest.json`) records serving layers, agents and
tools; this compact sidecar records each tool's `permitted_callers` scopes and `timeout_s` /
`idempotency` limits so every tool records its required scopes and limits without rewriting the
large manifest on every registry change. Published at `docs/capability-scopes.json`.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import chain, starmap
from typing import Any

from . import tool_registry

__all__ = ["SCHEMA", "build_tool_scope_catalog", "render_scope_catalog", "validate_scope_catalog"]

SCHEMA = "swarm.capability-scopes.v1"


def _scope_entry(owner: str, entry: dict[str, Any]) -> dict[str, Any]:
    raw_scopes = entry.get("permitted_callers")
    scopes = (
        sorted({item for item in raw_scopes if isinstance(item, str)})
        if isinstance(raw_scopes, list)
        else []
    )
    timeout_s = entry.get("timeout_s")
    idempotency = entry.get("idempotency")
    return {
        "owners": sorted({str(entry.get("owner") or owner)}),
        "required_scopes": scopes,
        "limits": {
            "timeout_s": timeout_s if isinstance(timeout_s, int) and not isinstance(timeout_s, bool) else None,
            "idempotency": str(idempotency) if isinstance(idempotency, str) else None,
        },
    }


def build_tool_scope_catalog() -> dict[str, Any]:
    doc = tool_registry.load_document()
    entries = {
        name: _scope_entry(owner, entry)
        for owner, entry in tool_registry.iter_entries(doc)
        if isinstance(entry, dict) and isinstance(name := entry.get("name"), str) and name
    }
    return {
        "schema": SCHEMA,
        "tools": {key: entries[key] for key in sorted(entries)},
        "summary": {"tools": len(entries)},
    }


def render_scope_catalog(catalog: dict[str, Any]) -> str:
    return json.dumps(catalog, sort_keys=True, separators=(",", ":")) + "\n"


def _entry_problems(name: Any, entry: Any) -> Iterator[str]:
    if not isinstance(entry, dict):
        yield f"{name}: entry must be an object"
        return
    scopes = entry.get("required_scopes")
    limits = entry.get("limits")
    if not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes):
        yield f"{name}: required_scopes must be a list of strings"
    if not isinstance(limits, dict) or set(limits) != {"timeout_s", "idempotency"}:
        yield f"{name}: limits must carry timeout_s and idempotency"


def validate_scope_catalog(catalog: dict[str, Any], expected_tools: set[str] | None = None) -> list[str]:
    problems: list[str] = []
    if catalog.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA!r}")
    tools = catalog.get("tools")
    if not isinstance(tools, dict) or not tools:
        problems.append("tools must be a non-empty object")
        return problems
    problems.extend(chain.from_iterable(starmap(_entry_problems, tools.items())))
    if expected_tools is not None:
        missing = sorted(expected_tools - set(tools))
        if missing:
            problems.append(f"missing tools: {', '.join(missing[:5])}")
    return problems
