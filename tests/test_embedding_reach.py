"""SW-7 — dual-plane lane recall (F2): per-plane provenance, independent
plane states in the capability map, and the TEI-killed fixture.

Discipline pinned throughout: provenance is read from real reply fields
only and never invented; with no plane data anywhere, recall and
write-back behave byte-identically to before SW-7.
"""

from __future__ import annotations

import json

import pytest

from swarm import embedding_reach, memory, recall, store_capabilities


@pytest.fixture(autouse=True)
def _clean_map():
    store_capabilities.reset()
    recall.reset_cache()
    yield
    store_capabilities.reset()
    recall.reset_cache()


# ---- plane_of: real fields only ---------------------------------------


def test_plane_of_top_level_and_aliases():
    assert embedding_reach.plane_of({"embedding_plane": "tei"}) == "vps-tei"
    assert embedding_reach.plane_of({"plane": "Mac-Mini"}) == "mac"
    assert embedding_reach.plane_of({"embedding_plane": "vps-tei"}) == "vps-tei"


def test_plane_of_nested_provenance_and_entry():
    assert embedding_reach.plane_of({"provenance": {"plane": "mac"}}) == "mac"
    assert embedding_reach.plane_of({"entry": {"embedding_plane": "tei"}}) == "vps-tei"
    assert embedding_reach.plane_of({"embeddings": {"embedding_plane": "mac"}}) == "mac"


def test_plane_of_absent_or_garbage_is_none_never_invented():
    assert embedding_reach.plane_of({}) is None
    assert embedding_reach.plane_of({"embedding_plane": "gcp"}) is None
    assert embedding_reach.plane_of({"embedding_plane": 42}) is None
    assert embedding_reach.plane_of(None) is None
    assert embedding_reach.plane_of(["embedding_plane"]) is None


# ---- capability map: planes independent (SPE-45231) --------------------


def test_plane_outcomes_fold_into_embeddings_state():
    assert store_capabilities.report_plane_outcome("tei", False, "timeout") == "degraded"
    assert store_capabilities.report_plane_outcome("tei", False, "timeout") == "down"
    assert store_capabilities.report_plane_outcome("mac", True, "ok") == "up"
    # One plane serving, one down: the function is degraded, not down.
    assert store_capabilities.get("embeddings") == "degraded"
    assert store_capabilities.plane_states() == {"vps-tei": "down", "mac": "up"}
    assert store_capabilities.planes_unavailable() == {"vps-tei": "down"}
    # Both out: the function is down (recall planning defers on this).
    store_capabilities.report_plane_outcome("mac", False, "refused")
    store_capabilities.report_plane_outcome("mac", False, "refused")
    assert store_capabilities.get("embeddings") == "down"
    # Recovery of one plane lifts the function back to degraded, then up.
    store_capabilities.report_plane_outcome("mac", True, "ok")
    assert store_capabilities.get("embeddings") == "degraded"
    store_capabilities.report_plane_outcome("vps-tei", True, "ok")
    assert store_capabilities.get("embeddings") == "up"


def test_plane_outcome_unknown_plane_and_no_signal_kinds():
    assert store_capabilities.report_plane_outcome("gcp", False, "down") == "unknown"
    assert store_capabilities.plane_states() == {"vps-tei": "unknown", "mac": "unknown"}
    store_capabilities.report_plane_outcome("mac", False, "off")
    store_capabilities.report_plane_outcome("mac", False, "busy")
    assert store_capabilities.plane_get("mac") == "unknown"
    # No plane facts at all: the function state is untouched.
    assert store_capabilities.get("embeddings") == "unknown"


def test_refresh_parses_plane_states_and_planes_outrank_aggregate():
    store_capabilities.refresh(
        health_reply={
            "stores": {
                "embeddings": "up",
                "embedding_planes": {"tei": "down", "mac": "healthy"},
            }
        }
    )
    assert store_capabilities.plane_states() == {"vps-tei": "down", "mac": "up"}
    # The reply's aggregate said "up"; the per-plane facts know better.
    assert store_capabilities.get("embeddings") == "degraded"


def test_refresh_without_plane_data_leaves_planes_unknown():
    store_capabilities.refresh(health_reply={"stores": {"memory": "up"}})
    assert store_capabilities.plane_states() == {"vps-tei": "unknown", "mac": "unknown"}


def test_reach_views_over_the_map():
    assert embedding_reach.plane_states() == {"vps-tei": "unknown", "mac": "unknown"}
    assert embedding_reach.serving_plane() is None
    assert embedding_reach.down_planes() == []
    store_capabilities.report_plane_outcome("mac", True, "ok")
    assert embedding_reach.serving_plane() == "mac"
    store_capabilities.report_plane_outcome("vps-tei", True, "ok")
    assert embedding_reach.serving_plane() == "vps-tei"
    entries = embedding_reach.degradation_entries("recall-fetch")
    assert entries == []
    store_capabilities.report_plane_outcome("vps-tei", False, "timeout")
    assert embedding_reach.down_planes() == ["vps-tei"]
    assert embedding_reach.degradation_entries("recall-fetch") == [
        {"function": "embeddings", "plane": "vps-tei", "state": "degraded", "window": "recall-fetch", "fallback": "surviving-plane"}
    ]


# ---- recall: the TEI-killed fixture (SPE-45235) ------------------------


def _entries(plane: str | None) -> list[dict]:
    entry = {"kind": "lesson", "text": "check the fuel mapping before the wave starts"}
    if plane is not None:
        entry["embedding_plane"] = plane
    return [entry]


def _wire_recall(monkeypatch, entries):
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", lambda tool, args, env=None, **kw: entries)


def test_fixture_tei_killed_packs_via_mac_plane_marked(monkeypatch):
    # TEI down (two failures), Mac serving: the reach fails over.
    store_capabilities.report_plane_outcome("vps-tei", False, "timeout")
    store_capabilities.report_plane_outcome("vps-tei", False, "timeout")
    store_capabilities.report_plane_outcome("mac", True, "ok")
    _wire_recall(monkeypatch, _entries("mac"))

    got = recall.fetch_pack("N7", "lane")
    assert got["source"] == "memory"  # no lane-visible failure
    assert [item["plane"] for item in got["pack"]] == ["mac"]
    assert got["degradations"] == [
        {"function": "embeddings", "plane": "vps-tei", "state": "down", "window": "recall-fetch", "fallback": "surviving-plane"}
    ]
    assert "plane: mac" in recall.render_section(got)


def test_both_planes_down_still_defers(monkeypatch):
    for plane in ("vps-tei", "mac"):
        store_capabilities.report_plane_outcome(plane, False, "refused")
        store_capabilities.report_plane_outcome(plane, False, "refused")
    assert store_capabilities.get("embeddings") == "down"
    _wire_recall(monkeypatch, _entries("mac"))
    plan = recall.planning_state()
    assert plan["proceed"] is False
    got = recall.fetch_pack("N7", "lane")
    assert got["source"] == "absent"
    assert got.get("deferral") == "defer-recall-planning"


def test_no_plane_data_keeps_pre_sw7_shapes(monkeypatch):
    _wire_recall(monkeypatch, _entries(None))
    got = recall.fetch_pack("N7", "lane")
    assert got["source"] == "memory"
    assert "degradations" not in got
    assert all("plane" not in item for item in got["pack"])
    assert recall.planning_state() == {"proceed": True, "reason": None, "function": None, "degradations": []}


# ---- write-back provenance (SPE-45228) ---------------------------------


def _wire_write(monkeypatch, reply: dict):
    raw = json.dumps(reply)
    monkeypatch.setattr(memory.substrate_client, "rest_post", lambda path, body, env=None: (200, raw))


def test_write_back_records_the_serving_plane(monkeypatch):
    _wire_write(
        monkeypatch,
        {"outcome": "accepted", "verified_persisted": True, "embedding_plane": "mac", "entry": {"id": "e1", "version": 1}},
    )
    outcome = memory.memory_write("retro", "global", "a lane lesson", correlation_id="c1", task_id="t1")
    assert outcome.ok
    assert outcome.embedding_plane == "mac"


def test_memory_local_extraction_agrees_with_canonical_reader():
    # memory.py's import surface is guard-pinned, so it carries a local
    # copy of the extraction; the two must agree on every shape.
    corpus = [
        {"embedding_plane": "tei"},
        {"plane": "Mac-Mini"},
        {"provenance": {"plane": "mac"}},
        {"entry": {"embedding_plane": "vps-tei"}},
        {"embeddings": {"embedding_plane": "mac"}},
        {"embedding_plane": "gcp"},
        {"embedding_plane": 42},
        {},
    ]
    for payload in corpus:
        assert memory._embedding_plane(payload) == embedding_reach.plane_of(payload), payload


def test_write_back_without_plane_field_records_none(monkeypatch):
    _wire_write(monkeypatch, {"outcome": "accepted", "verified_persisted": True, "entry": {"id": "e1", "version": 1}})
    outcome = memory.memory_write("retro", "global", "a lane lesson", correlation_id="c1", task_id="t1")
    assert outcome.ok
    assert outcome.embedding_plane is None
