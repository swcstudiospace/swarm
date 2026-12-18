"""Capability scope catalog: every registry tool records required scopes and limits deterministically."""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

from swarm import tool_registry
from swarm.capability_scopes import (
    SCHEMA,
    build_tool_scope_catalog,
    render_scope_catalog,
    validate_scope_catalog,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "_write_capability_scopes.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("_write_capability_scopes", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_catalog_covers_every_registry_tool_with_scopes_and_limits() -> None:
    catalog = build_tool_scope_catalog()
    registry_names = {
        str(entry.get("name"))
        for _, entry in tool_registry.iter_entries(tool_registry.load_document())
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    }
    assert validate_scope_catalog(catalog, registry_names) == []
    assert catalog["schema"] == SCHEMA
    assert catalog["summary"]["tools"] == len(registry_names)
    sample = catalog["tools"]["orch_registry_ping"]
    assert sample["required_scopes"] == ["A01"]
    assert sample["limits"] == {"timeout_s": 5, "idempotency": "idempotent"}


def test_checked_in_catalog_matches_deterministic_renderer_and_check_cli() -> None:
    rendered = render_scope_catalog(build_tool_scope_catalog())
    target = ROOT / "docs" / "capability-scopes.json"
    assert target.read_text(encoding="utf-8") == rendered
    script = _load_script()
    assert script.check_catalog(ROOT) == []
    assert script.check_files('{"schema":"stale"}\n', target) != []


def test_validate_flags_malformed_entries_and_missing_tools() -> None:
    catalog = copy.deepcopy(build_tool_scope_catalog())
    first = sorted(catalog["tools"])[0]
    catalog["tools"][first]["required_scopes"] = "A01"
    catalog["tools"][first]["limits"] = {"timeout_s": 1}
    problems = validate_scope_catalog(catalog, {"ghost_tool"})
    assert any("required_scopes" in problem for problem in problems)
    assert any("limits" in problem for problem in problems)
    assert any("missing tools" in problem for problem in problems)


def test_catalog_is_compact_json_under_review_budget() -> None:
    rendered = render_scope_catalog(build_tool_scope_catalog())
    assert len(rendered.encode("utf-8")) < 120_000
    assert json.loads(rendered)["schema"] == SCHEMA
