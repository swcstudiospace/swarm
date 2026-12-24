"""U36: fossil swarm-state.json migration — derivation forward + rollback + parity.

Fossil surface: the persisted swarm-state.json projection written by
SwarmStateStore.update() and read by SwarmStateStore.get(). The derivation
(TaskStore rows -> swarm_state + progress) already existed inside
observability.build_swarm_state; U36 moves it behind the existing public API,
deprecates the fossil write path in derived mode (loud signal, still writes),
and keeps rollback one env switch away. No stored data is deleted or rewritten.
"""
from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest

from swarm.observability import build_swarm_state
from swarm.phase_state_store import PhaseStateStore
from swarm.state_store import (
    SwarmStateStore,
    TriggerStore,
    fossil_write_deprecations,
    parity_report,
    state_source,
)
from swarm.taskstore import TaskStore

CORR = "u36-corr"


def _fixture_root(tmp_path: Path) -> Path:
    """TaskStore fixture: one DONE task + one IN_PROGRESS task on CORR.

    Seeded via create+update (the pattern in
    test_observability_review_fixes._seed): transition() to APPROVED is
    fail-closed on unsigned gate verdicts, which a derivation fixture
    neither needs nor should fabricate.
    """
    ts = TaskStore(root=tmp_path)
    try:
        for task_id, state in (("t-done", "DONE"), ("t-active", "IN_PROGRESS")):
            ts.create(task_id=task_id, correlation_id=CORR, capability="code.backend")
            ts.update(task_id, state=state)
    finally:
        ts.close()
    return tmp_path


def _record(store: SwarmStateStore, fn):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = fn()
    return out, [w for w in caught if issubclass(w.category, DeprecationWarning)]


def test_default_source_is_derived(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # DECISION-D13: default flipped to derived once PR #199 CI went green;
    # SWARM_STATE_SOURCE=legacy remains the one-env-var rollback.
    monkeypatch.delenv("SWARM_STATE_SOURCE", raising=False)
    assert state_source() == "derived"
    root = _fixture_root(tmp_path)
    build_swarm_state(corr=CORR, root=root)
    store = SwarmStateStore(root=root)
    assert store.get(corr=CORR)["swarm_state"] == "IN_PROGRESS"


def test_forward_derivation_parity_empty_on_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    # Canonical fossil write: build_swarm_state derives, then persists via update().
    written = build_swarm_state(corr=CORR, root=root)
    assert written["swarm_state"] == "IN_PROGRESS"
    assert written["progress"] == {"done": 1, "total": 2, "active": 1}

    report = parity_report(root, corr=CORR)
    assert report["ok"] is True
    assert report["diff"] == {}
    assert report["legacy"] == report["derived"] == {
        "swarm_state": "IN_PROGRESS",
        "correlation_id": CORR,
        "progress": {"done": 1, "total": 2, "active": 1},
    }

    derived = SwarmStateStore(root=root).get(corr=CORR)
    assert derived["swarm_state"] == "IN_PROGRESS"
    assert derived["progress"] == {"done": 1, "total": 2, "active": 1}


def test_rollback_switch_restores_fossil_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    monkeypatch.setenv("SWARM_STATE_SOURCE", "legacy")
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 2, "active": 0})

    # Fossil diverges from derivation now: parity report names the exact diff.
    report = parity_report(root, corr=CORR)
    assert report["ok"] is False
    assert set(report["diff"]) == {"swarm_state", "progress"}
    assert report["diff"]["swarm_state"] == {"legacy": "FAILED", "derived": "IN_PROGRESS"}

    # Rollback (legacy): get() is the fossil file, byte-for-byte the old behavior.
    assert store.get(corr=CORR)["swarm_state"] == "FAILED"
    # Forward (derived): same API, derived view wins.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    assert store.get(corr=CORR)["swarm_state"] == "IN_PROGRESS"


def test_deprecated_fossil_write_warns_but_still_functions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    store = SwarmStateStore(root=root)
    before = fossil_write_deprecations()
    out, warns = _record(store, lambda: store.update("IN_PROGRESS", corr=CORR,
                                                     progress={"done": 1, "total": 2, "active": 1}))
    assert len(warns) == 1
    assert "SWARM_STATE_SOURCE" in str(warns[0].message)
    assert fossil_write_deprecations() == before + 1
    # Still functioning: return value and both fossil files carry the write.
    assert out["swarm_state"] == "IN_PROGRESS"
    assert json.loads(store.swarm_path.read_text())["swarm_state"] == "IN_PROGRESS"
    assert json.loads(store.claude_path.read_text())["swarm_state"] == "IN_PROGRESS"


def test_legacy_write_path_is_silent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SWARM_STATE_SOURCE", "legacy")
    store = SwarmStateStore(root=tmp_path)
    before = fossil_write_deprecations()
    _, warns = _record(store, lambda: store.update("RUNNING", corr=CORR))
    assert warns == []
    assert fossil_write_deprecations() == before


def test_negative_control_non_deprecated_paths_unchanged(tmp_path: Path) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        phases = PhaseStateStore(tmp_path / "phase-tasks.db")
        phases.put_phase_state({"phase_id": "9", "stage": "verification",
                                "verdict": "unverified", "correlation_id": "c1"})
        assert phases.get_phase_state("9")["verdict"] == "unverified"

        triggers = TriggerStore(tmp_path / "trigger-tasks.db")
        assert triggers.seen_trigger("tid-1") is False
        assert triggers.seen_trigger("tid-1") is True
        triggers.forget("tid-1")
        assert triggers.seen_trigger("tid-1") is False
    assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []


def test_unread_trigger_record_alias_removed() -> None:
    # Removal proof: zero callers of TriggerStore.record by grep across
    # swarm/ scripts/ tests/ hooks/ omp/src/ (other .record( hits are
    # unrelated objects). Code-only surface; no stored data touched.
    assert not hasattr(TriggerStore, "record")
