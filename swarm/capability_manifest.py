"""Single-source capability manifest: agents, registry tools and serving-layer inventories.

The manifest is deterministic (sorted keys/lists) so it can be published byte-identically to
``docs/capability-manifest.json`` and ``omp/capability-manifest.json`` (Wave 27/30). Validation
checks schema, unique tool names, python handler file existence and agent script existence.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import tool_registry
from .errors import ErrorCode, SwarmError

__all__ = ["SCHEMA", "build_capability_manifest", "render_manifest", "validate_manifest"]

SCHEMA = "swarm.capability-manifest.v1"
_NIF_FN = re.compile(r"^\s*pub fn ([a-z_][a-z0-9_]*)\(", re.M)
_SERVER_ROUTE = re.compile(r'\.route\(\s*"([^"]+)"')
_OMP_TOOL = re.compile(r'name:\s*"(swarm_[a-z_]+)"')
_PY_STRING = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"')


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot read capability manifest source {path}: {exc}") from exc


def _handler_file(handler: str) -> str | None:
    module = handler.split(":", 1)[0].strip()
    if not module:
        return None
    return module.replace(".", "/") + ".py"


def _pyo3_exports(root: Path) -> list[str]:
    text = _read_text(root / "swarm" / "_native.pyi")
    marker = text.find("__all__")
    if marker < 0:
        return []
    start = text.find("[", marker)
    end = text.find("]", start) if start >= 0 else -1
    if start < 0 or end < 0:
        return []
    return sorted(set(_PY_STRING.findall(text[start:end])))


def _nif_exports(root: Path) -> list[str]:
    text = _read_text(root / "crates" / "gsd-nif" / "src" / "lib.rs")
    return sorted(set(_NIF_FN.findall(text)))


def _http_routes(root: Path) -> list[str]:
    text = _read_text(root / "crates" / "gsd-server" / "src" / "lib.rs")
    return sorted(set(_SERVER_ROUTE.findall(text)))


def _omp_tools(root: Path) -> list[str]:
    text = _read_text(root / "omp" / "src" / "tools.ts")
    return sorted(set(_OMP_TOOL.findall(text)))


def build_capability_manifest(root: Path) -> dict[str, Any]:
    """Build the deterministic capability manifest for the repository rooted at `root`."""
    try:
        doc = json.loads(_read_text(root / "agents.json"))
    except json.JSONDecodeError as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"agents.json is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("agents"), list):
        raise SwarmError(ErrorCode.E_INPUT, "agents.json must carry an agents list")
    agents: list[dict[str, Any]] = []
    for entry in doc["agents"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise SwarmError(ErrorCode.E_INPUT, "agents.json entry is missing an id")
        capabilities = entry.get("capabilities") or []
        scripts = entry.get("scripts") or []
        if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
            raise SwarmError(ErrorCode.E_INPUT, f"agent {entry['id']} capabilities must be strings")
        if not isinstance(scripts, list) or any(not isinstance(item, str) for item in scripts):
            raise SwarmError(ErrorCode.E_INPUT, f"agent {entry['id']} scripts must be strings")
        agents.append(
            {
                "id": entry["id"],
                "code": str(entry.get("code") or ""),
                "slug": str(entry.get("slug") or ""),
                "capabilities": sorted(capabilities),
                "scripts": sorted(scripts),
            }
        )
    agents.sort(key=lambda agent: str(agent["id"]))

    registry_doc = tool_registry.load_document()
    tools: list[dict[str, Any]] = []
    for owner, entry in tool_registry.iter_entries(registry_doc):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        owners = sorted({str(entry.get("owner") or owner)})
        permitted = entry.get("permitted_callers")
        required_scopes = (
            sorted({str(scope) for scope in permitted if isinstance(scope, str)})
            if isinstance(permitted, list)
            else []
        )
        timeout_raw = entry.get("timeout_s")
        timeout_s = (
            timeout_raw
            if isinstance(timeout_raw, int) and not isinstance(timeout_raw, bool)
            else None
        )
        idem_raw = entry.get("idempotency")
        limits = {
            "timeout_s": timeout_s,
            "idempotency": idem_raw if isinstance(idem_raw, str) else None,
        }
        tools.append(
            {
                "name": name,
                "owners": owners,
                "entrypoint": str(entry.get("entrypoint") or ""),
                "handler": str(entry.get("handler") or ""),
                "serving_layers": ["python"],
                "required_scopes": required_scopes,
                "limits": limits,
            }
        )
    tools.sort(key=lambda tool: str(tool["name"]))

    nif_exports = _nif_exports(root)
    pyo3_exports = _pyo3_exports(root)
    http_routes = _http_routes(root)
    omp_tools = _omp_tools(root)
    unmapped = [str(tool["name"]) for tool in tools if not tool["serving_layers"]]
    return {
        "schema": SCHEMA,
        "agents": agents,
        "tools": tools,
        "serving_layers": {
            "pyo3_exports": pyo3_exports,
            "nif_exports": nif_exports,
            "http_routes": http_routes,
            "omp_tools": omp_tools,
        },
        "summary": {
            "agents": len(agents),
            "tools": len(tools),
            "by_serving_layer": {
                "python": sum(1 for tool in tools if "python" in tool["serving_layers"]),
            },
            "unmapped": unmapped,
        },
    }


def render_manifest(manifest: dict[str, Any]) -> str:
    """Canonical JSON rendering (sorted keys, 2-space indent, trailing newline)."""
    return json.dumps(manifest, sort_keys=True, indent=2) + "\n"


def validate_manifest(manifest: dict[str, Any], root: Path) -> list[str]:
    """Return a list of manifest problems (empty means valid)."""
    problems: list[str] = []
    if manifest.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA!r}")
    agents = manifest.get("agents")
    tools = manifest.get("tools")
    if not isinstance(agents, list) or not agents:
        problems.append("agents must be a non-empty list")
    if not isinstance(tools, list) or not tools:
        problems.append("tools must be a non-empty list")
    if problems:
        return problems

    assert isinstance(agents, list) and isinstance(tools, list)
    seen_agents: set[str] = set()
    for idx, agent in enumerate(agents):
        if not isinstance(agent, dict):
            problems.append(f"agent[{idx}] is not an object")
            continue
        agent_id = agent.get("id")
        if not isinstance(agent_id, str) or not agent_id:
            problems.append(f"agent[{idx}] has an invalid id")
            continue
        if agent_id in seen_agents:
            problems.append(f"duplicate agent id: {agent_id}")
        seen_agents.add(agent_id)
        scripts = agent.get("scripts")
        if not isinstance(scripts, list) or any(not isinstance(s, str) for s in scripts):
            problems.append(f"agent {agent_id}: scripts must be a list of strings")
            continue
        for script in scripts:
            candidates = (root / script, root / "scripts" / script)
            if not any(candidate.is_file() for candidate in candidates):
                problems.append(f"agent {agent_id}: script missing: {script}")

    seen_tools: set[str] = set()
    for idx, tool in enumerate(tools):
        if not isinstance(tool, dict):
            problems.append(f"tool[{idx}] is not an object")
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            problems.append(f"tool[{idx}] has an invalid name")
            continue
        if name in seen_tools:
            problems.append(f"duplicate tool name: {name}")
        seen_tools.add(name)
        layers = tool.get("serving_layers")
        if not isinstance(layers, list) or not layers:
            problems.append(f"tool {name}: no serving layer recorded")
            continue
        scopes = tool.get("required_scopes")
        if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
            problems.append(f"tool {name}: required_scopes must be a list of strings")
        limits = tool.get("limits")
        if not isinstance(limits, dict) or set(limits) != {"timeout_s", "idempotency"}:
            problems.append(f"tool {name}: limits must carry timeout_s and idempotency")
        if "python" in layers:
            rel = _handler_file(str(tool.get("handler") or ""))
            if rel is None or not (root / rel).is_file():
                problems.append(f"tool {name}: python handler file missing ({tool.get('handler')!r})")
    return problems
