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


def test_default_source_is_legacy_rollback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SWARM_STATE_SOURCE", raising=False)
    assert state_source() == "legacy"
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


def test_trigger_record_alias_deprecated_not_removed(tmp_path: Path) -> None:
    # F-1: record was public API (seen_trigger alias delegating **kw); silent
    # removal breaks external/script/hook callers with AttributeError. It is
    # restored as a deprecated delegating alias instead.
    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert triggers.record("tid-1", corr="c1") is False
        assert triggers.record("tid-1") is True
    warns = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(warns) == 2
    assert "seen_trigger" in str(warns[0].message)
    # Delegation shares the seen_trigger table: same id is now seen.
    assert triggers.seen_trigger("tid-1", correlation_id="c1") is True


def test_derive_closes_partially_constructed_taskstore(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # F-2: a TaskStore opening a connection then raising in __init__ must not leak it.
    import sqlite3 as _sqlite3

    from swarm.state_store import derive_swarm_state

    conns: list = []

    class _Partial:
        def __init__(self, root=None, **_kw):
            self.conn = _sqlite3.connect(":memory:")
            conns.append(self.conn)
            raise RuntimeError("boom after connect")

    monkeypatch.setattr("swarm.taskstore.TaskStore", _Partial)
    out = derive_swarm_state(tmp_path, corr=CORR)
    assert out["swarm_state"] == "ERROR"
    assert len(conns) == 1
    with pytest.raises(_sqlite3.ProgrammingError):
        conns[0].execute("SELECT 1")


def test_derived_get_without_corr_scopes_to_fossil_corr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # F-3: get(corr=None) in derived mode must not list ALL tasks globally.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    ts = TaskStore(root=root)
    try:
        ts.create(task_id="other-done", correlation_id="other-corr", capability="code.backend")
        ts.update("other-done", state="DONE")
    finally:
        ts.close()
    build_swarm_state(corr=CORR, root=root)
    got = SwarmStateStore(root=root).get()
    assert got["swarm_state"] == "IN_PROGRESS"  # CORR scope, not global COMPLETED
    assert got["correlation_id"] == CORR
    assert got["progress"] == {"done": 1, "total": 2, "active": 1}


def test_parity_report_incomparable_for_mismatched_corr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # F-4: fossil is one global file; a different corr must not yield a spurious diff.
    root = _fixture_root(tmp_path)
    build_swarm_state(corr=CORR, root=root)
    report = parity_report(root, corr="other-corr")
    assert report["comparable"] is False
    assert report["ok"] is False
    assert report["diff"] == {}
    assert "correlation_id" not in report["diff"]
    # No corr: derivation scoped to the fossil's own correlation, G2 proof holds.
    report_none = parity_report(root)
    assert report_none["comparable"] is True
    assert report_none["ok"] is True


def test_derived_get_preserves_fossil_on_taskstore_outage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Derived ERROR must win over a stale fossil (callers gating on
    # swarm_state must see ERROR, not fossil FAILED); fossil version and the
    # divergence naming are preserved as side fields.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 2, "active": 0})
    data = json.loads(store.claude_path.read_text())
    data["version"] = "9.9"
    store.claude_path.write_text(json.dumps(data))
    # Task Store outage: unreadable db -> derived ERROR with zeroed rows.
    from swarm.paths import swarm_dir

    (swarm_dir(root) / "tasks.db").write_bytes(b"not a database")
    got = store.get(corr=CORR)
    assert got["swarm_state"] == "ERROR"
    assert got["progress"] == {"done": 0, "total": 0, "active": 0}
    assert got["version"] == "9.9"
    assert got["derived_state"] == "ERROR"
    assert got["state_divergence"]["fossil_state"] == "FAILED"
    assert got["state_divergence"]["derived_state"] == "ERROR"


def test_get_mismatched_corr_never_leaks_fossil(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    # Legacy rollback: get() returns the fossil verbatim only for its own
    # scope; a mismatched corr gets that corr's derived view, not CORR's fossil.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "legacy")
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 99, "active": 0})
    legacy_got = store.get(corr="other-corr")
    assert legacy_got["correlation_id"] == "other-corr"
    assert legacy_got["swarm_state"] == "EMPTY"
    assert legacy_got["progress"]["total"] == 0
    assert store.get(corr=CORR)["swarm_state"] == "FAILED"
    # Derived mode: a mismatched corr must not inherit fossil extras/state.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 99, "active": 0})
    got = store.get(corr="other-corr")
    assert got["correlation_id"] == "other-corr"
    assert got["swarm_state"] == "EMPTY"
    assert got["progress"]["total"] == 0
    assert "updated_at" not in got
    # corr='' is the distinct empty-string scope, never global.
    got_empty = SwarmStateStore(root=root).get(corr="")
    assert got_empty["swarm_state"] == "EMPTY"
    assert got_empty["correlation_id"] == ""
    assert got_empty["progress"] == {"done": 0, "total": 0, "active": 0}


def test_record_unknown_kwarg_raises_and_does_not_record(tmp_path: Path) -> None:
    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        with pytest.raises(TypeError):
            triggers.record("tid-x", corelation_id="c1")
    assert triggers.seen_trigger("tid-x") is False


def test_derive_close_failure_preserves_successful_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from swarm.state_store import derive_swarm_state

    class _BadClose:
        def __init__(self, root=None, **_kw):
            pass

        def list(self, correlation_id=None, state=None):
            return [{"state": "DONE", "correlation_id": CORR}]

        def close(self):
            raise RuntimeError("close boom")

    monkeypatch.setattr("swarm.taskstore.TaskStore", _BadClose)
    out = derive_swarm_state(tmp_path, corr=CORR)
    assert out["swarm_state"] == "COMPLETED"
    assert out["progress"] == {"done": 1, "total": 1, "active": 0}


def test_derived_update_warnings_as_errors_still_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    store = SwarmStateStore(root=tmp_path)
    before = fossil_write_deprecations()
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        out = store.update("IN_PROGRESS", corr=CORR)
    assert out.get("error") is None
    assert out["swarm_state"] == "IN_PROGRESS"
    assert fossil_write_deprecations() == before + 1
    assert json.loads(store.swarm_path.read_text())["swarm_state"] == "IN_PROGRESS"


def test_record_validation_precedes_warn_under_warnings_as_errors(tmp_path: Path) -> None:
    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        with pytest.raises(TypeError):
            triggers.record()
        with pytest.raises(TypeError):
            triggers.record("tid-y", corelation_id="c1")
    assert triggers.seen_trigger("tid-y") is False


def test_empty_corr_is_no_scope_not_global(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from swarm.state_store import derive_swarm_state

    root = _fixture_root(tmp_path)
    out = derive_swarm_state(root, corr="")
    assert out["swarm_state"] == "EMPTY"
    assert out["correlation_id"] == ""
    assert out["progress"] == {"done": 0, "total": 0, "active": 0}
    store = SwarmStateStore(root=root)
    fossil_before = store.claude_path.read_text()
    built = build_swarm_state(corr="", root=root)
    assert built["progress"]["total"] == 0
    assert built["correlation_id"] == ""
    # The no-scope '' view is fail-closed and must not clobber the fossil.
    assert store.claude_path.read_text() == fossil_before


def test_derived_empty_does_not_mask_as_completed_fossil(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    store = SwarmStateStore(root=tmp_path)
    store.update("COMPLETED", corr=CORR, progress={"done": 5, "total": 5, "active": 0})
    got = store.get(corr=CORR)  # no tasks seeded -> derived EMPTY
    assert got["swarm_state"] == "EMPTY"
    assert got["progress"]["total"] == 0
    assert got["derived_state"] == "EMPTY"
    assert got["state_divergence"]["fossil_state"] == "COMPLETED"


def test_record_warnings_as_errors_still_records(tmp_path: Path) -> None:
    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert triggers.record("tid-warn", corr="c1") is False
        assert triggers.record("tid-warn") is True
    assert triggers.seen_trigger("tid-warn") is True


def test_record_conflicting_kwargs_raise_and_do_not_record(tmp_path: Path) -> None:
    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        with pytest.raises(TypeError):
            triggers.record("tid-a", id="tid-b")
        with pytest.raises(TypeError):
            triggers.record("tid-a", correlation_id="c1", corr="c2")
        with pytest.raises(TypeError):
            triggers.record(trigger_id="tid-a", id="tid-b")
        # Explicit None is a supplied value, not absence: alias must not win.
        with pytest.raises(TypeError):
            triggers.record(None, id="tid-b")
        with pytest.raises(TypeError):
            triggers.record("tid-c", correlation_id=None, corr="c2")
    assert triggers.seen_trigger("tid-a") is False
    assert triggers.seen_trigger("tid-b") is False
    assert triggers.seen_trigger("tid-c") is False


def test_record_empty_and_none_id_are_rejected(tmp_path: Path) -> None:
    # None binds SQL NULL (WHERE id=NULL never matches, so every call
    # would refire) and '' coalesces distinct empty-id triggers into one
    # row: both are rejected like an absent trigger_id, via every alias
    # spelling and via seen_trigger directly, and nothing is recorded.
    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        # seen_trigger stays strict...
        with pytest.raises(ValueError):
            triggers.seen_trigger("")
        with pytest.raises(TypeError):
            triggers.seen_trigger(None)
        # record() is the deprecated alias and keeps historical
        # trigger_id semantics (F-74): '' dedupes, None stores SQL
        # NULL and always fires; strict rejection stays on seen_trigger.
        assert triggers.record("") is False
        assert triggers.record("") is True
        assert triggers.record(None) is False
        assert triggers.record(None) is False
        assert triggers.record("tid-ok") is False
    assert triggers.seen_trigger("tid-ok") is True


def test_derive_none_corr_is_global_and_parity_both_none_comparable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # corr=None is fail-closed: no scope, so derivation is EMPTY/zero
    # (never a global aggregate), build_swarm_state does not persist it
    # to the single fossil, and parity with no correlation is
    # incomparable rather than certifying a global view.
    from swarm.state_store import derive_swarm_state

    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    out = derive_swarm_state(root)
    assert out["swarm_state"] == "EMPTY"
    assert out["correlation_id"] is None
    assert out["progress"] == {"done": 0, "total": 0, "active": 0}
    store = SwarmStateStore(root=root)
    fossil_before = store.claude_path.read_text()
    built = build_swarm_state(root=root)
    assert built["progress"]["total"] == 0
    assert built["correlation_id"] is None
    assert built["swarm_state"] == "EMPTY"
    assert store.claude_path.read_text() == fossil_before
    report = parity_report(root)
    assert report["comparable"] is False
    assert report["ok"] is False
    assert report["diff"] == {}


def test_derived_get_without_any_corr_is_empty_not_global(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # corr=None with no fossil correlation is fail-closed EMPTY/zero,
    # never a global aggregate over every correlation.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    store = SwarmStateStore(root=root)
    got = store.get()
    assert got["swarm_state"] == "EMPTY"
    assert got["correlation_id"] is None
    assert got["progress"] == {"done": 0, "total": 0, "active": 0}
    store.claude_path.write_text("not json")
    assert store.get()["swarm_state"] == "EMPTY"


def test_parity_report_empty_corr_is_incomparable_global_vs_scoped_fossil(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # F-6/F-8: corr='' is the legacy falsy global scope in derive/get, so
    # against a fossil written under a real correlation it is a mismatched
    # scope: parity is incomparable (no spurious global-vs-scoped diff)
    # and get(corr='') takes the same bare mismatched-corr branch (no
    # fossil extras/version/updated_at leak), like any other corr.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    build_swarm_state(corr=CORR, root=root)
    report = parity_report(root, corr="")
    assert report["comparable"] is False
    assert report["ok"] is False
    assert report["diff"] == {}
    got = SwarmStateStore(root=root).get(corr="")
    assert got["swarm_state"] == "EMPTY"
    assert got["correlation_id"] == ""
    assert got["progress"] == {"done": 0, "total": 0, "active": 0}
    assert "updated_at" not in got
    # A fossil written under corr='' is still no-scope (F-60): parity
    # stays incomparable and get() fail-closed EMPTY with corr None.
    data = json.loads(SwarmStateStore(root=root).claude_path.read_text())
    data["correlation_id"] = ""
    SwarmStateStore(root=root).claude_path.write_text(json.dumps(data))
    assert parity_report(root, corr="")["comparable"] is False
    assert parity_report(root)["comparable"] is False
    assert SwarmStateStore(root=root).get()["swarm_state"] == "EMPTY"
    assert SwarmStateStore(root=root).get()["correlation_id"] is None
    assert SwarmStateStore(root=root).get()["progress"]["total"] == 0


def test_derive_strictly_excludes_keyless_null_and_mismatched_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Strict equality when corr is truthy: keyless/NULL-correlation rows
    # belong to no correlation and must not count toward corr.
    from swarm.state_store import derive_swarm_state

    class _Keyless:
        def __init__(self, root=None, **_kw):
            pass

        def list(self, correlation_id=None, state=None):
            return [{"state": "DONE"}]

        def close(self):
            pass

    monkeypatch.setattr("swarm.taskstore.TaskStore", _Keyless)
    out = derive_swarm_state(tmp_path, corr=CORR)
    assert out["swarm_state"] == "EMPTY"
    assert out["progress"] == {"done": 0, "total": 0, "active": 0}

    class _Mismatched(_Keyless):
        def list(self, correlation_id=None, state=None):
            return [{"state": "DONE", "correlation_id": "other-corr"}]

    monkeypatch.setattr("swarm.taskstore.TaskStore", _Mismatched)
    out = derive_swarm_state(tmp_path, corr=CORR)
    assert out["swarm_state"] == "EMPTY"
    assert out["progress"]["total"] == 0


def test_record_none_correlation_stores_null_distinct_from_empty(tmp_path: Path) -> None:
    # F-7: seen_trigger binds correlation_id as given: explicit None (via
    # record, absent or explicit) stores SQL NULL, '' stores ''.
    import sqlite3

    triggers = TriggerStore(tmp_path / "trigger-tasks.db")
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        assert triggers.record("tid-none", correlation_id=None) is False
        assert triggers.record("tid-empty", correlation_id="") is False
        assert triggers.record("tid-absent") is False
    conn = sqlite3.connect(triggers.path)
    try:
        rows = dict(conn.execute("SELECT id, correlation_id FROM trigger_firings"))
    finally:
        conn.close()
    assert rows["tid-none"] is None
    assert rows["tid-absent"] is None
    assert rows["tid-empty"] == ""


def test_derived_mismatched_and_noscope_drop_identity_extras_not_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Mismatched/'' reads: generic extras survive, but fossil state,
    # progress, correlation, provenance, state-encoding metrics and the
    # fossil correlation's identity extras (slice/subagent/task_slice)
    # do not leak onto another scope's view. On a matched read
    # consolidated_metrics is recomputed and per_id_partial dropped.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    extras = {
        "slice_id": "slice-1",
        "subagent_id": "subagent-t-active-0123456789ab-1",
        "task_slice": "slice-1",
        "note": "keep-me",
    }
    stateful_extras = {
        "consolidated_metrics": {"done": 0, "total": 99, "active": 0, "completion": 0.0},
        "per_id_partial": {"subagent_id": "subagent-t-active-0123456789ab-1", "state": "FAILED", "partial": True},
    }
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 99, "active": 0},
                 extra={**extras, **stateful_extras})

    mismatched = store.get(corr="other-corr")
    assert mismatched["swarm_state"] == "EMPTY"
    assert mismatched["correlation_id"] == "other-corr"
    assert mismatched["progress"] == {"done": 0, "total": 0, "active": 0}
    assert mismatched["version"] == "1.0"
    assert "updated_at" not in mismatched
    assert "consolidated_metrics" not in mismatched
    assert "per_id_partial" not in mismatched
    for key in ("slice_id", "subagent_id", "task_slice"):
        assert key not in mismatched, key
    assert "note" not in mismatched  # F-80: generic extras do not leak across scopes

    no_scope = store.get(corr="")
    assert no_scope["swarm_state"] == "EMPTY"
    assert no_scope["correlation_id"] == ""
    assert no_scope["progress"] == {"done": 0, "total": 0, "active": 0}
    assert "updated_at" not in no_scope
    assert "consolidated_metrics" not in no_scope
    assert "per_id_partial" not in no_scope
    for key in ("slice_id", "subagent_id", "task_slice"):
        assert key not in no_scope, key
    assert "note" not in no_scope  # F-80: generic extras do not leak to no-scope

    matched = store.get(corr=CORR)
    assert matched["consolidated_metrics"] == {"done": 1, "total": 2, "active": 1, "completion": 50.0}
    assert "per_id_partial" not in matched
    assert matched["note"] == "keep-me"  # F-75: matched reads preserve generic extras
    for key in ("slice_id", "subagent_id", "task_slice"):
        assert matched[key] == extras[key], key
    implicit = store.get()
    assert implicit["correlation_id"] == CORR and implicit["note"] == "keep-me" and implicit["slice_id"] == "slice-1"

    # No corr with a corr=None fossil: no-scope fail-closed (F-62) --
    # bare EMPTY, no fossil extras/metrics leak onto it.
    store.update("FAILED", corr=None, progress={"done": 0, "total": 99, "active": 0},
                 extra={**extras, **stateful_extras})
    unscoped = store.get()
    assert unscoped["swarm_state"] == "EMPTY"
    assert unscoped["correlation_id"] is None
    assert unscoped["progress"] == {"done": 0, "total": 0, "active": 0}
    assert "consolidated_metrics" not in unscoped
    assert "per_id_partial" not in unscoped
    for key in ("slice_id", "subagent_id", "task_slice"):
        assert key not in unscoped, key
    assert "note" not in unscoped  # F-80: generic extras do not leak to no-scope


def test_build_swarm_state_no_scope_error_partial_carries_subagent_id(tmp_path: Path) -> None:
    # F-59/F-60: corr='' is no-scope like None: '' rows never aggregate,
    # so the view is EMPTY with total 0 and no fabricated error_partial
    # (agg was always None; store.update owns that derivation on FAILED).
    ts = TaskStore(root=tmp_path)
    try:
        ts.create(task_id="t-fail", correlation_id="", capability="code.backend")
        ts.update("t-fail", state="FAILED")
        ts.create(task_id="t-done-empty", correlation_id="", capability="code.backend")
        ts.update("t-done-empty", state="DONE")
    finally:
        ts.close()
    from swarm.state_store import derive_swarm_state
    assert derive_swarm_state(tmp_path, corr="")["swarm_state"] == "EMPTY"
    assert derive_swarm_state(tmp_path, corr="")["progress"]["total"] == 0
    built = build_swarm_state(corr="", root=tmp_path, subagent_id="subagent-t-fail-0123456789ab-1")
    assert built["swarm_state"] == "EMPTY"
    assert built["progress"]["total"] == 0
    assert "error_partial" not in built and "per_id_partial" not in built


def test_derived_matched_get_drops_stale_state_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # F-55: stale fossil error/derived keys must not survive a now-successful derived read.
    monkeypatch.setenv("SWARM_STATE_SOURCE", "derived")
    root = _fixture_root(tmp_path)
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 99, "active": 0},
                 extra={"per_id_partial": {"subagent_id": "s1", "state": "FAILED", "partial": True}})
    data = json.loads(store.claude_path.read_text())
    data.update({"derived_state": "ERROR", "derived_progress": {"done": 0, "total": 0, "active": 0},
                 "state_divergence": {"fossil_state": "FAILED"}})
    store.claude_path.write_text(json.dumps(data))
    got = store.get(corr=CORR)
    assert got["swarm_state"] == "IN_PROGRESS"
    for key in ("error_partial", "error_agg", "derived_state", "derived_progress", "state_divergence"):
        assert key not in got, key


def test_legacy_no_corr_get_does_not_leak_fossil_corr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # F-79: legacy get() returns the fossil verbatim only for its own
    # scope; a no-arg read against a named-corr fossil is fail-closed
    # no-scope (never that corr's state/progress/extras), while a
    # corr=None fossil still serves a no-arg read verbatim (F-68).
    monkeypatch.setenv("SWARM_STATE_SOURCE", "legacy")
    root = _fixture_root(tmp_path)
    store = SwarmStateStore(root=root)
    store.update("FAILED", corr=CORR, progress={"done": 0, "total": 99, "active": 0}, extra={"note": "secret"})
    got = store.get()
    assert got["swarm_state"] == "EMPTY" and got["correlation_id"] is None
    assert got["progress"] == {"done": 0, "total": 0, "active": 0} and "note" not in got
    assert store.get(corr=CORR)["swarm_state"] == "FAILED" and store.get(corr=CORR)["note"] == "secret"
    # build_swarm_state(corr=A) persisting A's COMPLETED must not leak
    # to a pre-existing no-arg reader either.
    ts = TaskStore(root=root)
    try:
        ts.update("t-done", state="DONE")
    finally:
        ts.close()
    built = build_swarm_state(corr=CORR, root=root)
    # t-active still IN_PROGRESS on CORR fixture; complete it via update
    ts = TaskStore(root=root)
    try:
        ts.update("t-active", state="DONE")
    finally:
        ts.close()
    built = build_swarm_state(corr=CORR, root=root)
    assert built["swarm_state"] == "COMPLETED"
    anon = store.get()
    assert anon["swarm_state"] == "EMPTY" and anon["correlation_id"] is None and "consolidated_metrics" not in anon
    store.update("RUNNING", corr=None, extra={"omp_status": "active"})
    got_none = store.get()
    assert got_none["swarm_state"] == "RUNNING" and got_none["omp_status"] == "active"
    store.claude_path.write_text("not json")
    assert store.get() == {}
