"""SW-3 — wave scheduling on the cross-project corpus (SB-7 adapter).

Discipline pinned throughout: the corpus is reached only through
substrate_client; with the corpus unavailable (including SB-7 not
landed yet) every record is byte-identical to the pre-SW-3 path, and
corpus keys appear only where the corpus actually contributed.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from types import SimpleNamespace

import pytest

from conftest import ROOT

from swarm import cost_model, cross_project_corpus as corpus
from swarm import store_capabilities

spec2 = importlib.util.spec_from_file_location("orch_plan_sw3", ROOT / "scripts" / "orch_plan.py")
orch_plan = importlib.util.module_from_spec(spec2)
sys.modules.setdefault("orch_plan_sw3", orch_plan)
spec2.loader.exec_module(orch_plan)


@pytest.fixture(autouse=True)
def _clean():
    corpus.reset_cache()
    store_capabilities.reset()
    yield
    corpus.reset_cache()
    store_capabilities.reset()


def _wire(monkeypatch, reply):
    monkeypatch.setattr(corpus.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(corpus.substrate_client, "mcp_call", lambda tool, args, env=None, **kw: {"cost_corpus": {"version": 1}})
    monkeypatch.setattr(corpus.substrate_client, "mcp_call_json", lambda tool, args, env=None, **kw: reply)


def test_fetch_unadvertised_corpus_tool_is_never_called(monkeypatch):
    # SB-7 not landed: graph_health carries no corpus section, so the
    # (nonexistent) corpus tool must not be called — an unknown-tool
    # transport failure would trip substrate_client's shared backoff
    # and suppress the run's events tee / handoffs (the SW-3 CI find).
    monkeypatch.setattr(corpus.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(corpus.substrate_client, "mcp_call", lambda tool, args, env=None, **kw: {"stores": {"index": "up"}})

    def boom(*a, **kw):
        raise AssertionError("graph_cost_history called without advertisement")

    monkeypatch.setattr(corpus.substrate_client, "mcp_call_json", boom)
    assert corpus.fetch_corpus(use_cache=False)["available"] is False


# ---- adapter: parsing + availability (SPE-45251) ------------------------


def test_fetch_unavailable_without_substrate(monkeypatch):
    monkeypatch.setattr(corpus.substrate_client, "enabled", lambda env=None: False)
    got = corpus.fetch_corpus(use_cache=False)
    assert got == {"available": False, "samples": {}, "provenance": {}}


def test_fetch_parses_per_archetype_shapes(monkeypatch):
    _wire(monkeypatch, {
        "build": {"samples": [{"seconds": 120, "project": "agent-realm", "ts": 1000}, {"seconds": 90}]},
        "docs": [42],
        "junk": [{"nope": True}],
    })
    got = corpus.fetch_corpus(use_cache=False)
    assert got["available"] is True
    assert got["samples"]["build"][0] == {"seconds": 120.0, "ts": 1000.0, "project": "agent-realm"}
    assert got["samples"]["build"][1] == {"seconds": 90.0}
    assert got["samples"]["docs"] == [{"seconds": 42.0}]
    assert "junk" not in got["samples"]
    # provenance counts corpus samples; only NAMED projects are named
    assert got["provenance"]["build"] == {"corpus_n": 2, "projects": {"agent-realm": 1}}
    assert got["provenance"]["docs"] == {"corpus_n": 1, "projects": {}}


def test_fetch_parses_row_list_shape(monkeypatch):
    _wire(monkeypatch, [{"archetype": "build", "seconds": 10, "project": "claude-ultrathink"}])
    got = corpus.fetch_corpus(use_cache=False)
    assert got["available"] is True
    assert got["samples"]["build"] == [{"seconds": 10.0, "project": "claude-ultrathink"}]


def test_fetch_garbage_reply_is_unavailable(monkeypatch):
    _wire(monkeypatch, {"build": "not-a-list"})
    assert corpus.fetch_corpus(use_cache=False)["available"] is False
    _wire(monkeypatch, None)
    corpus.reset_cache()
    assert corpus.fetch_corpus(use_cache=False)["available"] is False


def test_fetch_index_down_makes_no_call(monkeypatch):
    store_capabilities.refresh(health_reply={"stores": {"index": "down"}})

    def boom(*a, **kw):
        raise AssertionError("corpus called while the index is down")

    monkeypatch.setattr(corpus.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(corpus.substrate_client, "mcp_call_json", boom)
    assert corpus.fetch_corpus(use_cache=False)["available"] is False


def test_merge_samples_provenance():
    local = {"build": [100.0, 200.0], "docs": [50.0]}
    fetched = {
        "available": True,
        "samples": {"build": [{"seconds": 300.0, "project": "agent-realm"}, {"seconds": 400.0}]},
        "provenance": {"build": {"corpus_n": 2, "projects": {"agent-realm": 1}}},
    }
    merged, prov = corpus.merge_samples(local, fetched)
    assert len(merged["build"]) == 4 and len(merged["docs"]) == 1
    assert prov == {"build": {"local_n": 2, "corpus_n": 2, "projects": {"agent-realm": 1}}}
    # distributions consume the merged shape directly
    dists = cost_model.distributions(merged)
    assert dists["build"]["n"] == 4


# ---- plan record: merged drift + citation (SPE-45253) --------------------


def _fake_store(rows):
    return SimpleNamespace(list=lambda: list(rows))


def test_plan_record_drifts_on_merged_corpus_and_cites(monkeypatch):
    now = time.time()
    rows = [  # local history: build used to take ~1000s, all old
        {"correlation_id": "other", "state": "DONE", "capability": "build.x",
         "created_at": now - 30 * 86400, "updated_at": now - 30 * 86400 + 1000.0},
        {"correlation_id": "other", "state": "DONE", "capability": "build.x",
         "created_at": now - 29 * 86400, "updated_at": now - 29 * 86400 + 1100.0},
    ]
    # Corpus: build recently dropped to ~100s (4 samples, stamped now),
    # against a long corpus history of ~2000s runs (6 old samples).
    # History includes recent by design (recent is a subset), so the
    # baseline p50 stays high and the divergence flags.
    fetched = {
        "available": True,
        "samples": {"build": [{"seconds": 100.0, "ts": now - 60, "project": "agent-substrate"}] * 4
                    + [{"seconds": 2000.0, "ts": now - 40 * 86400, "project": "agent-substrate"}] * 6},
        "provenance": {"build": {"corpus_n": 10, "projects": {"agent-substrate": 10}}},
    }
    monkeypatch.setattr(corpus, "fetch_corpus", lambda env=None, **kw: fetched)
    record = orch_plan._cost_plan_record(_fake_store(rows), "corr-new", [{"capability": "build.x", "notes": {}}])
    assert record["status"] == "drift-flagged"
    assert record["corpus"] == {"build": {"local_n": 2, "corpus_n": 10, "projects": {"agent-substrate": 10}}}
    assert record["drift"]["build"]["flagged"] is True
    # The plan record also cites the distributions the wave ordering
    # derives from, over the merged history (2 local + 10 corpus).
    assert record["distributions"]["build"]["n"] == 12
    assert record["distributions"]["build"]["mark"] == "ok"


def test_plan_record_without_corpus_has_no_corpus_key(monkeypatch):
    now = time.time()
    rows = [
        {"correlation_id": "other", "state": "DONE", "capability": "build.x",
         "created_at": now - 86400, "updated_at": now - 86400 + 1000.0},
    ]
    monkeypatch.setattr(corpus, "fetch_corpus", lambda env=None, **kw: {"available": False, "samples": {}, "provenance": {}})
    record = orch_plan._cost_plan_record(_fake_store(rows), "corr-new", [{"capability": "build.x", "notes": {}}])
    assert "corpus" not in record
    assert "distributions" not in record
