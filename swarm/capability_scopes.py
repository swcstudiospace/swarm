"""Compact per-tool required-scopes and limits catalog (kept out of the large runtime manifest).

The runtime capability manifest (`docs/capability-manifest.json`) records serving layers, agents and
tools; this compact sidecar records each tool's `permitted_callers` scopes and `timeout_s` /
`idempotency` limits so every tool records its required scopes and limits without rewriting the
large manifest on every registry change. Published at `docs/capability-scopes.json`.
"""
from __future__ import annotations

import json
from typing import Any

from . import tool_registry

__all__ = ["SCHEMA", "build_tool_scope_catalog", "render_scope_catalog", "validate_scope_catalog"]

SCHEMA = "swarm.capability-scopes.v1"


def build_tool_scope_catalog() -> dict[str, Any]:
    doc = tool_registry.load_document()
    entries: dict[str, dict[str, Any]] = {}
    for owner, entry in tool_registry.iter_entries(doc):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        raw_scopes = entry.get("permitted_callers")
        scopes = (
            sorted({item for item in raw_scopes if isinstance(item, str)})
            if isinstance(raw_scopes, list)
            else []
        )
        timeout_s = entry.get("timeout_s")
        idempotency = entry.get("idempotency")
        entries[name] = {
            "owners": sorted({str(entry.get("owner") or owner)}),
            "required_scopes": scopes,
            "limits": {
                "timeout_s": timeout_s if isinstance(timeout_s, int) and not isinstance(timeout_s, bool) else None,
                "idempotency": str(idempotency) if isinstance(idempotency, str) else None,
            },
        }
    return {
        "schema": SCHEMA,
        "tools": {key: entries[key] for key in sorted(entries)},
        "summary": {"tools": len(entries)},
    }


def render_scope_catalog(catalog: dict[str, Any]) -> str:
    return json.dumps(catalog, sort_keys=True, separators=(",", ":")) + "\n"


def validate_scope_catalog(catalog: dict[str, Any], expected_tools: set[str] | None = None) -> list[str]:
    problems: list[str] = []
    if catalog.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA!r}")
    tools = catalog.get("tools")
    if not isinstance(tools, dict) or not tools:
        problems.append("tools must be a non-empty object")
        return problems
    for name, entry in tools.items():
        if not isinstance(entry, dict):
            problems.append(f"{name}: entry must be an object")
            continue
        scopes = entry.get("required_scopes")
        limits = entry.get("limits")
        if not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes):
            problems.append(f"{name}: required_scopes must be a list of strings")
        if not isinstance(limits, dict) or set(limits) != {"timeout_s", "idempotency"}:
            problems.append(f"{name}: limits must carry timeout_s and idempotency")
    if expected_tools is not None:
        missing = sorted(expected_tools - set(tools))
        if missing:
            problems.append(f"missing tools: {', '.join(missing[:5])}")
    return problems
