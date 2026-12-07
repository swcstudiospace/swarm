"""SP-7: every engine_select route default resolves to a cited decision.

The registry (``swarm/engine_defaults.py``) is the record; this suite proves
it covers every ``Route.default`` / gate route that goes through
``swarm/engine_select.py`` by introspecting those sources (AST for the
``Route(`` constructions and ``run_gate_engine`` calls, plus the runtime
``orch_status`` selector and the ``gate_route`` factory), and that each
decision's ``default`` equals the value the route's expression actually
resolves to. No expected-route list is hard-coded here: the discovered set
is computed from the sources and must equal the registry's set, so a new
route added without a decision fails this suite.

Check-script rows cover ``scripts/check_engine_binary.py``: missing,
non-executable and stale binaries exit 1 with a clear message; a fresh
executable exits 0.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
ENGINE_DEFAULTS = ROOT / "swarm" / "engine_defaults.py"
CHECK_SCRIPT = ROOT / "scripts" / "check_engine_binary.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


engine_defaults = _load_module("sp7_engine_defaults_under_test", ENGINE_DEFAULTS)
ENGINE_SELECT_PATH = ROOT / "swarm" / "engine_select.py"


def _module_constants(path: Path) -> dict[str, str]:
    """Module-level ``NAME = "value"`` string constants of a source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                constants[node.targets[0].id] = node.value.value
    return constants


def _default_source(node: ast.Call) -> str | None:
    """The registry ``source`` of a ``Route(`` call's ``default`` expression."""
    for keyword in node.keywords:
        if keyword.arg == "default" and isinstance(keyword.value, ast.Lambda):
            body = keyword.value.body
            if isinstance(body, ast.Name):
                return body.id
            if isinstance(body, ast.Constant) and isinstance(body.value, str):
                return f"inline:{body.value}"
    return None


def _discovered_sources() -> dict[tuple[str, str], str]:
    """Every ``(script, source)`` a route default is discovered from the sources.

    Scans ``swarm/engine_select.py`` and ``scripts/*.py``: each ``Route(``
    contributes its default's source (a ``DEFAULT_ENGINE*`` name or
    ``inline:<value>``), each ``run_gate_engine`` contributes ``gate_route``
    (the factory it instantiates). The value is the source location.
    """
    discovered: dict[tuple[str, str], str] = {}
    paths = [ENGINE_SELECT_PATH, *sorted((ROOT / "scripts").glob("*.py"))]
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        script = path.stem
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name == "Route":
                source = _default_source(node)
                if source is not None:
                    discovered[(script, source)] = f"{path.relative_to(ROOT)}:{getattr(node, 'lineno', '?')}"
            elif name == "run_gate_engine":
                discovered[(script, "gate_route")] = f"{path.relative_to(ROOT)}:{getattr(node, 'lineno', '?')}"
    return discovered


def test_registry_covers_every_discovered_route_default() -> None:
    discovered = _discovered_sources()
    registry = {(decision.script, decision.source): decision.route_id for decision in engine_defaults.decisions().values()}
    # A new Route without a decision (or a decision without a route) fails here.
    assert set(discovered) == set(registry), (
        f"missing decisions for: {sorted(set(discovered) - set(registry))}; "
        f"stale decisions for: {sorted(set(registry) - set(discovered))}"
    )


def test_each_decision_matches_the_value_its_source_resolves_to() -> None:
    constants = _module_constants(ROOT / "scripts" / "orch_status.py")
    inline_value = "python"
    for decision in engine_defaults.decisions().values():
        if decision.source.startswith("DEFAULT_ENGINE"):
            assert constants.get(decision.source) == decision.default, decision.route_id
        elif decision.source.startswith("inline:"):
            assert decision.source == f"inline:{decision.default}" == f"inline:{inline_value}", decision.route_id
            assert decision.default in ("python", "rust")
        elif decision.source == "gate_route":
            assert decision.default in ("python", "rust")
        else:  # pragma: no cover - a new source kind must be classified here
            raise AssertionError(f"unclassified source for {decision.route_id}: {decision.source}")
        assert decision.rationale.strip() and decision.evidence.strip()
        assert decision.kind in ("default-by-data", "default-by-decision")


def test_orch_status_selector_defaults_are_the_registered_ones() -> None:
    module = _load_module("sp7_orch_status_under_test", ROOT / "scripts" / "orch_status.py")
    registered = sorted(
        decision.default for decision in engine_defaults.decisions().values() if decision.script == "orch_status"
    )
    actual = sorted(route.default() for route in module.SELECTOR.routes)
    assert actual == registered == ["python", "python", "python"]


def test_gate_factory_default_is_the_registered_one() -> None:
    engine_select = _load_module("sp7_engine_select_under_test", ENGINE_SELECT_PATH)
    route = engine_select.gate_route(lambda argv: True, "sp7-probe")
    decision = engine_defaults.get_decision("engine_select:gate_route")
    assert route.default() == decision.default


def test_missing_binary_fails(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "gsd_engine"
    result = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--bin", str(missing), "--root", str(tmp_path), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "fail"
    assert "missing" in body["message"] and "cargo build -p gsd-adapter --bin gsd_engine" in body["message"]


def test_non_executable_binary_fails(tmp_path: Path) -> None:
    binary = tmp_path / "gsd_engine"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(binary, 0o644)
    result = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--bin", str(binary), "--root", str(tmp_path), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "fail"
    assert "not executable" in body["message"]


def _fake_binary_and_rust(tmp_path: Path, binary_newer: bool) -> Path:
    binary = tmp_path / "gsd_engine"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(binary, 0o755)
    rust = tmp_path / "crates" / "gsd-adapter" / "src" / "main.rs"
    rust.parent.mkdir(parents=True, exist_ok=True)
    rust.write_text("fn main() {}\n", encoding="utf-8")
    older = 1_700_000_000
    os.utime(binary, (older + 100, older + 100) if binary_newer else (older, older))
    os.utime(rust, (older + 100, older + 100) if binary_newer else (older + 200, older + 200))
    return binary


def test_stale_binary_fails(tmp_path: Path) -> None:
    binary = _fake_binary_and_rust(tmp_path, binary_newer=False)
    result = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--bin", str(binary), "--root", str(tmp_path), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "fail"
    assert "stale" in body["message"]


def test_fresh_executable_binary_passes(tmp_path: Path) -> None:
    binary = _fake_binary_and_rust(tmp_path, binary_newer=True)
    result = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--bin", str(binary), "--root", str(tmp_path), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "ok"
    assert body["binary"] == str(binary)
