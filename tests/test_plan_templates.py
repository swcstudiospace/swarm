"""X3 graph-shaped planning: planner docs context + template citation.

- Docs recall is always Hindsight-only with the lightrag-unavailable mark
  (LightRAG has no consumer surface); Substrate-down still plans from the
  brief, degraded and marked. Fail-open throughout.
- When ``find_template`` returns a prior graph, the plan record cites
  {source_graph, adopted shape} and the citation resolves to the source
  graph's plan record. Uncited plans are unchanged (no ``template`` key).
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT
from swarm import store_capabilities


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def orch_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    for name in (
        "SWARM_SIGNING_KEY",
        "SWARM_ED25519_KEY",
        "SWARM_ED25519_KEY_FILE",
        "SWARM_REQUIRE_KEY",
        "SWARM_ALLOW_INSECURE_DEV_KEY",
        "SWARM_AGENT_SESSION",
        "SWARM_CHILD",
        "SUBSTRATE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    store_capabilities.reset()
    yield _load("orch_plan_templates", "scripts/orch_plan.py")
    store_capabilities.reset()


def _plan_args(**overrides):
    args = SimpleNamespace(
        graph_id=None,
        brief=None,
        brief_text="template fixture brief",
        plan=None,
        slices=None,
        slices_json=None,
        pattern="hotfix",
        prefix="BOOT",
        risk_class="medium",
        priority="P1",
        acceptance=["fixture acceptance"],
        workbook=None,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def _plan_ctx(tmp_path, corr):
    from swarm.script_base import Ctx

    return Ctx("A01", "orch_plan", "ignored-caller-task", corr, False, tmp_path)


def _read_plan(result):
    return json.loads(Path(result["plan_file"]).read_text())


# ------------------------------------------------------------- docs context


def test_docs_context_hindsight_only_mark(orch_plan, tmp_path):
    """Substrate off: docs record is Hindsight-only with the mark, degraded."""
    result = orch_plan.run(_plan_args(), _plan_ctx(tmp_path, "corr-docs-off"))
    docs = result["docs_context"]
    assert docs["source"] == "hindsight-only"
    assert docs["lightrag"] == "unavailable"
    assert docs["status"] == "degraded"
    assert docs["reason"] == "substrate-off"
    assert docs["items"] == []
    assert len(docs["queries"]) == 2
    plan = _read_plan(result)
    assert plan["docs_context"] == docs
    assert "template" not in plan  # empty archive: uncited, unchanged
    assert "docs context: hindsight-only (lightrag unavailable, degraded)" in result["summary"]


def test_docs_context_items_when_substrate_answers(orch_plan, tmp_path, monkeypatch):
    """Substrate up: items land, but the source stays Hindsight-only."""
    from swarm import memory as swarm_memory
    from swarm import substrate_client

    entries = [{"id": "m1", "text": "runbook excerpt"}, {"id": "m2", "text": "design note"}]
    monkeypatch.setattr(substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(swarm_memory, "memory_query", lambda query, limit=10, scope=None: list(entries))
    result = orch_plan.run(_plan_args(), _plan_ctx(tmp_path, "corr-docs-ok"))
    docs = result["docs_context"]
    assert docs["source"] == "hindsight-only"
    assert docs["lightrag"] == "unavailable"
    assert docs["status"] == "ok"
    assert "reason" not in docs
    assert docs["items"] == entries
    assert store_capabilities.get("docs") == "up"
    assert _read_plan(result)["docs_context"] == docs


def test_substrate_down_still_plans_from_brief(orch_plan, tmp_path, monkeypatch):
    """memory_search raising: the plan still lands, docs degraded and marked."""
    from swarm import memory as swarm_memory
    from swarm import substrate_client

    def boom(query, limit=10, scope=None):
        raise RuntimeError("substrate down")

    monkeypatch.setattr(substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(swarm_memory, "memory_query", boom)
    result = orch_plan.run(_plan_args(), _plan_ctx(tmp_path, "corr-docs-down"))
    assert result["status"] == "ok"
    assert len(result["tasks"]) == 8  # hotfix pattern untouched by docs absence
    docs = result["docs_context"]
    assert docs["source"] == "hindsight-only"
    assert docs["lightrag"] == "unavailable"
    assert docs["status"] == "degraded"
    assert docs["reason"] == "substrate-error"
    assert _read_plan(result)["docs_context"] == docs


def test_docs_unavailable_per_x1_map_skips_search(orch_plan, tmp_path, monkeypatch):
    """X1 map says docs down: no query is attempted, degraded with the reason."""
    from swarm import memory as swarm_memory
    from swarm import substrate_client

    monkeypatch.setattr(substrate_client, "enabled", lambda env=None: True)
    store_capabilities.report_outcome("docs", False, "error")
    store_capabilities.report_outcome("docs", False, "error")
    assert store_capabilities.get("docs") == "down"
    calls = []
    monkeypatch.setattr(swarm_memory, "memory_query", lambda query, limit=10, scope=None: calls.append(query) or [])
    result = orch_plan.run(_plan_args(), _plan_ctx(tmp_path, "corr-docs-map"))
    assert calls == []
    docs = result["docs_context"]
    assert docs["status"] == "degraded"
    assert docs["reason"] == "docs unavailable per X1 capability map"


# ------------------------------------------------------- template citation


def test_template_citation_lands_and_resolves(orch_plan, tmp_path):
    """A second plan cites the first: source_graph + adopted shape, followable."""
    first = orch_plan.run(_plan_args(prefix="AA"), _plan_ctx(tmp_path, "corr-tmpl-a"))
    assert "template" not in _read_plan(first)  # nothing to cite yet
    second = orch_plan.run(_plan_args(prefix="AB"), _plan_ctx(tmp_path, "corr-tmpl-b"))
    citation = second["template"]
    assert citation["status"] == "cited"
    assert citation["source_graph"] == "corr-tmpl-a"
    assert citation["resolves_to"] == "plans/corr-tmpl-a.json"
    assert citation["resolves"] is True
    adopted = citation["adopted_shape"]
    assert adopted["size"] == len(second["tasks"])
    assert adopted["size_band"] == "m"  # hotfix pattern: 8 tasks
    assert sum(adopted["wave_sizes"]) == len(second["tasks"])
    source_shape = citation["source_shape"]
    assert source_shape["size"] == len(first["tasks"])
    # Followable: the cited record exists and names the cited correlation.
    target = Path(second["plan_file"]).parent / "corr-tmpl-a.json"
    assert target.is_file()
    assert json.loads(target.read_text())["correlation_id"] == "corr-tmpl-a"
    plan = _read_plan(second)
    assert plan["template"] == citation
    assert "template: cites corr-tmpl-a (plans/corr-tmpl-a.json)" in second["summary"]


def test_uncited_plan_record_unchanged(orch_plan, tmp_path):
    """No prior graph: no template key, tasks and fabric exactly as before."""
    result = orch_plan.run(_plan_args(), _plan_ctx(tmp_path, "corr-tmpl-solo"))
    assert "template" not in result
    plan = _read_plan(result)
    assert "template" not in plan
    assert plan["fabric"]["status"] == "fabric-absent"
