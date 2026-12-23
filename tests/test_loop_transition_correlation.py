"""U31: Transition->GoT correlation, idempotent apply, orphan metric.

Pins the additive ``phase_id`` envelope field (the U7
``phases[].id`` GoT node id, beside the already-present
``graph_id``), the seq-keyed idempotent apply path, and the orphan
snapshot metric on ``swarm.loop_contract``.
"""
from __future__ import annotations

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError
from swarm.phase_state_store import PhaseStateStore


@pytest.fixture(autouse=True)
def _capture_sink():
    captured: list[dict] = []
    loop_contract.set_sink(captured.append)
    yield captured
    loop_contract.set_sink(None)


def _event(entity_id: str, *, graph_id=None, phase_id=None, frm=None, to="CREATED", **kw):
    return loop_contract.build_transition_event(
        table="swarm.taskstore", entity_kind="task", entity_id=entity_id,
        frm=frm, to=to, graph_id=graph_id, phase_id=phase_id, **kw)


# --- envelope field ---------------------------------------------------------

def test_phase_id_round_trips_and_defaults_none(_capture_sink):
    ev = _event("u31-env-1", graph_id="plan:abc", phase_id="U31")
    loop_contract.validate_event(ev)
    assert ev["graph_id"] == "plan:abc"
    assert ev["phase_id"] == "U31"

    plain = _event("u31-env-2")
    assert plain["phase_id"] is None
    assert plain["graph_id"] is None


def test_legacy_envelope_without_phase_id_still_validates():
    ev = _event("u31-legacy-1", graph_id="g-legacy")
    del ev["phase_id"]
    loop_contract.validate_event(ev)  # pre-U31 record, no raise


def test_non_string_phase_id_fails_closed():
    ev = _event("u31-bad-1")
    ev["phase_id"] = 31
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev)


# --- idempotent apply --------------------------------------------------------

def test_apply_twice_is_one_effective_record(_capture_sink):
    ev = _event("u31-apply-1", graph_id="g1", phase_id="n1")
    before = loop_contract.transition_metrics()
    ring_before = len([e for e in loop_contract.recent_events()
                       if e["entity"]["id"] == "u31-apply-1"])

    assert loop_contract.apply_transition_event(ev) is True
    assert loop_contract.apply_transition_event(dict(ev)) is False

    after = loop_contract.transition_metrics()
    assert after["applied"] == before["applied"] + 1
    assert after["duplicates"] == before["duplicates"] + 1
    ring_after = len([e for e in loop_contract.recent_events()
                      if e["entity"]["id"] == "u31-apply-1"])
    assert ring_after == ring_before + 1
    assert _capture_sink == []  # apply records; it does not emit to the sink


def test_fresh_seq_same_transition_applies_again():
    first = _event("u31-fresh-1", graph_id="g1", phase_id="n1", frm="CREATED", to="VALIDATED")
    second = _event("u31-fresh-1", graph_id="g1", phase_id="n1", frm="CREATED", to="VALIDATED")
    assert first["seq"] != second["seq"]
    assert loop_contract.apply_transition_event(first) is True
    assert loop_contract.apply_transition_event(second) is True
    assert loop_contract.transition_dedupe_key(first) != loop_contract.transition_dedupe_key(second)
    assert loop_contract.transition_dedupe_key(first) == loop_contract.transition_dedupe_key(dict(first))


def test_emit_of_identical_record_fires_sink_once(_capture_sink):
    ev = loop_contract.emit_transition(
        table="swarm.taskstore", entity_kind="task", entity_id="u31-emit-1",
        frm=None, to="CREATED", graph_id="g1", correlation_id="c-u31", phase_id="n1")
    assert ev is not None and ev["phase_id"] == "n1"
    assert len(_capture_sink) == 1
    # A replay of the identical ledger record must not re-emit.
    assert loop_contract.apply_transition_event(dict(ev)) is False
    assert len(_capture_sink) == 1


# --- orphan metric -----------------------------------------------------------

def test_orphan_increments_and_correlated_does_not():
    before = loop_contract.transition_metrics()

    orphan = _event("u31-orphan-1")  # no graph_id: no GoT parent
    assert loop_contract.apply_transition_event(orphan) is True

    correlated = _event("u31-corr-1", graph_id="plan:u31", phase_id="U31")
    assert loop_contract.apply_transition_event(correlated) is True

    graph_only = _event("u31-corr-2", graph_id="plan:u31")
    assert loop_contract.apply_transition_event(graph_only) is True

    after = loop_contract.transition_metrics()
    assert after["orphans"] == before["orphans"] + 1
    assert after["correlated"] == before["correlated"] + 2
    assert after["applied"] == before["applied"] + 3


def test_phase_id_without_graph_parent_is_still_orphan():
    before = loop_contract.transition_metrics()
    ev = _event("u31-orphan-2", phase_id="U31")  # phase locates nothing sans graph
    assert loop_contract.apply_transition_event(ev) is True
    after = loop_contract.transition_metrics()
    assert after["orphans"] == before["orphans"] + 1
    assert after["correlated"] == before["correlated"]


def test_duplicate_apply_never_double_counts_orphans():
    before = loop_contract.transition_metrics()
    ev = _event("u31-orphan-3")
    assert loop_contract.apply_transition_event(ev) is True
    assert loop_contract.apply_transition_event(dict(ev)) is False
    after = loop_contract.transition_metrics()
    assert after["orphans"] == before["orphans"] + 1
    assert after["applied"] == before["applied"] + 1
    assert after["duplicates"] == before["duplicates"] + 1


def test_replay_older_than_dedupe_bound_still_dedupes():
    # F-36: eviction must never forget a key; a replay older than the
    # former 512 bound still dedupes instead of re-applying.
    ev = _event("u31-old-replay-1", graph_id="g1")
    assert loop_contract.apply_transition_event(ev) is True
    for i in range(600):
        loop_contract.apply_transition_event(_event(f"u31-filler-{i}"))
    before = loop_contract.transition_metrics()
    assert loop_contract.apply_transition_event(dict(ev)) is False
    assert loop_contract.transition_metrics()["applied"] == before["applied"]


def test_metrics_snapshot_is_a_copy():
    snap = loop_contract.transition_metrics()
    snap["orphans"] = -1
    assert loop_contract.transition_metrics()["orphans"] >= 0


# --- wiring where available --------------------------------------------------

def test_phase_store_emits_phase_id(tmp_path, _capture_sink):
    store = PhaseStateStore(tmp_path / "tasks.db")
    store.put_phase_state({"phase_id": "31", "stage": "undiscussed", "verdict": "unverified",
                           "correlation_id": "c-31"})
    store.transition_phase("31", "discussing", correlation_id="c-31")
    events = [e for e in _capture_sink if e["table"] == "swarm.workflow"]
    assert len(events) == 1
    assert events[0]["phase_id"] == "31"
    assert events[0]["entity"] == {"kind": "phase", "id": "31"}
