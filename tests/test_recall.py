"""W7 recall-fed lanes: advisory packs, assignment section, with/without delta, span sampling."""

import importlib.util

import pytest

from conftest import ROOT

from swarm import recall
from swarm import substrate_tee as tee_mod


# --- fetch_pack ---------------------------------------------------------------------


def test_fetch_pack_absent_without_substrate_never_raises(monkeypatch):
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)
    out = recall.fetch_pack("T-1", "code.backend", None)
    assert out == {"pack": [], "source": "absent", "node_id": "T-1"}


def test_fetch_pack_classifies_and_caps(monkeypatch):
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)
    entries = [
        {"kind": "lesson", "text": "cache keys need a version suffix"},
        {"text": "rework loop caused by stale handover"},
        {"kind": "fact", "text": "plain outcome text"},
        {"text": " "},  # empty: skipped
    ]
    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", lambda tool, args, env=None, **kw: entries)
    out = recall.fetch_pack("T-9", "code.backend", None)
    assert out["source"] == "memory" and out["node_id"] == "T-9"
    assert [p["kind"] for p in out["pack"]] == ["lesson", "rework-cause", "outcome"]
    assert all(set(p) == {"kind", "text"} for p in out["pack"])


def test_fetch_pack_fail_open_on_client_error(monkeypatch):
    from swarm import store_capabilities

    recall.reset_cache()  # isolation: the last-good pack cache is process-global
    store_capabilities.reset()  # isolation: the X1 map is process-global
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)

    def boom(*a, **kw):
        raise RuntimeError("substrate exploded")

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", boom)
    assert recall.fetch_pack("T-1", "x") == {"pack": [], "source": "absent", "node_id": "T-1"}


def test_fetch_pack_error_with_cached_pack_serves_stale(monkeypatch):
    """An error WITH a cached pack serves the stale pack (intended X1 behavior)."""
    from swarm import store_capabilities

    recall.reset_cache()
    store_capabilities.reset()
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)
    entries = [{"kind": "lesson", "text": "seed the cache before the lane run"}]
    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", lambda *a, **kw: entries)
    first = recall.fetch_pack("T-1", "x")
    assert first["source"] == "memory" and len(first["pack"]) == 1

    def boom(*a, **kw):
        raise RuntimeError("substrate exploded")

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", boom)
    out = recall.fetch_pack("T-1", "x")
    assert out["source"] == "stale" and out.get("stale") is True
    assert out["pack"] == first["pack"] and out["node_id"] == "T-1"


def test_render_section_absent_is_empty_and_present_is_advisory():
    assert recall.render_section({"pack": [], "source": "absent"}) == ""
    section = recall.render_section({"pack": [{"kind": "outcome", "text": "A05 finished in 2 turns"}]})
    assert "prior outcomes for similar nodes - the gate decides" in section
    assert "[outcome] A05 finished in 2 turns" in section


# --- assignment wiring ---------------------------------------------------------------


def _load_swarm_run():
    spec = importlib.util.spec_from_file_location("swarm_run_w7_under_test", ROOT / "scripts" / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.build_envelope = lambda **kw: {"fixed": True, "msg_type": kw["msg_type"]}
    mod.sign_envelope = lambda env, **kw: env
    return mod


def _task():
    return {
        "task_id": "T1-recall",
        "correlation_id": "corr-recall",
        "capability": "code.backend",
        "title": "backend slice",
        "budget": {"max_wall_s": 60},
        "inputs": {},
        "acceptance": [],
        "risk_class": "low",
        "priority": 1,
        "attempt": 1,
        "rework_loops": 0,
        "notes_json": {"brief_excerpt": "build it"},
        "depends_on": [],
    }


class FakeStore:
    def __init__(self):
        self.notes = {}

    def set_notes(self, tid, **kv):
        self.notes.setdefault(tid, {}).update(kv)


def test_pack_absent_assignment_identical_minus_pack(tmp_path, monkeypatch):
    mod = _load_swarm_run()
    repo = tmp_path / "work"
    repo.mkdir()
    store = FakeStore()
    absent = mod.assignment_prompt(store, _task(), {"id": "A05"}, repo)
    assert "## Recall" not in absent
    # recall presence is recorded even when absent, so the delta is measurable
    assert store.notes["T1-recall"]["recall"] == {"present": False, "items": 0}
    monkeypatch.setattr(
        recall,
        "fetch_pack",
        lambda nid, arch="", env=None, **kw: {"pack": [{"kind": "lesson", "text": "use retries"}], "source": "memory", "node_id": nid},
    )
    store_with = FakeStore()
    with_pack = mod.assignment_prompt(store_with, _task(), {"id": "A05"}, repo)
    assert store_with.notes["T1-recall"]["recall"] == {"present": True, "items": 1}
    section = recall.render_section({"pack": [{"kind": "lesson", "text": "use retries"}]})
    assert with_pack == absent.replace("## Working repository", section.lstrip("\n") + "\n## Working repository", 1)


# --- measured delta ------------------------------------------------------------------


def test_compare_groups_by_notes_recall_present():
    rows = [
        {"notes_json": {"recall": {"present": True, "items": 2}}, "rework_loops": 0},
        {"notes_json": {"recall": {"present": True, "items": 1}}, "rework_loops": 2},
        {"notes": {"recall": {"present": False, "items": 0}}, "rework_loops": 1},
        {"notes_json": {"recall": {"present": False, "items": 0}}, "rework_loops": 0},
        {"rework_loops": 0},  # no recall note: counts as absent
    ]
    out = recall.compare(rows)
    assert out["with_pack"] == {"rework_rate": 0.5, "first_pass_rate": 0.5, "n": 2}
    assert out["without_pack"]["n"] == 3
    assert out["without_pack"]["rework_rate"] == pytest.approx(1 / 3)
    assert out["without_pack"]["first_pass_rate"] == pytest.approx(2 / 3)


def test_compare_empty_is_zero():
    assert recall.compare([]) == {
        "with_pack": {"rework_rate": 0.0, "first_pass_rate": 0.0, "n": 0},
        "without_pack": {"rework_rate": 0.0, "first_pass_rate": 0.0, "n": 0},
    }


# --- span sampling -------------------------------------------------------------------


def test_sampling_gate_and_failure_always_sampled():
    gate = {"type": "span.gate", "correlation_id": "c", "task_id": "t", "status": "ok"}
    fail = {"type": "span.tool", "correlation_id": "c", "task_id": "t", "status": "FAILED"}
    for span in (gate, fail):
        for i in range(5):
            assert tee_mod.should_sample_span({**span, "name": f"s{i}"}) is True
    assert tee_mod.kind_for("span.tool") == "tool.call"
    assert tee_mod.kind_for("span.gate") == "note"


def test_sampling_routine_is_deterministic_one_in_n():
    span = {"type": "span.tool", "correlation_id": "c", "task_id": "t", "name": "read"}
    # deterministic: same key, same verdict, any N
    assert tee_mod.should_sample_span(span) == tee_mod.should_sample_span(dict(span))
    # N=1 samples everything routine
    assert tee_mod.should_sample_span(span, {"SWARM_SPAN_SAMPLE": "1"}) is True
    # distribution over distinct keys approximates 1-in-10
    sampled = sum(
        tee_mod.should_sample_span({"type": "span.tool", "correlation_id": "c", "task_id": f"t{i}", "name": "read"}) for i in range(2000)
    )
    assert 120 <= sampled <= 300
    assert tee_mod.span_sample_n({}) == 10
    assert tee_mod.span_sample_n({"SWARM_SPAN_SAMPLE": "1-in-5"}) == 5


def test_emit_span_writes_runlog_event_keyed_corr_task_step(tmp_path):
    tee_mod._SPAN_COUNTS.update({"total": 0, "sampled": 0})
    record = tee_mod.emit_span(
        correlation_id="corr-1", task_id="T-1", step="step-3", span_kind="gate", status="ok", name="qa", root=tmp_path
    )
    assert record["type"] == "span.gate" and record["correlation_id"] == "corr-1"
    assert record["task_id"] == "T-1" and record["payload"]["step"] == "step-3"
    counts = tee_mod.span_counts()
    assert counts["total"] == 1 and counts["sampled"] == 1
    summary = tee_mod.span_summary()
    assert summary["span"]["sampled"] == 1 and summary["span"]["total"] == 1
