"""SP-5 Realm profile: one sandboxed lifecycle, three events in ONE trace.

Loaded by file path (importlib) so the package build of `swarm/profiles/`
cannot race sibling lanes. Realm is reached only through the injectable
transports seam (host/stub pattern in swarm/realm.py): every transport here
is a double; the anchor double returns the anchored proof the unlanded
anchor_position surface cannot yet answer.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from swarm.errors import ErrorCode, SwarmError  # noqa: E402

_spec = importlib.util.spec_from_file_location("sp5_realm_profile", REPO / "swarm" / "profiles" / "realm.py")
profile_mod = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(profile_mod)

RealmProfile = profile_mod.RealmProfile
PLACEMENT_CHECKED = profile_mod.PLACEMENT_CHECKED
LANE_ATTACHED = profile_mod.LANE_ATTACHED
LANE_VIEWING = profile_mod.LANE_VIEWING
ROLLBACK_EXECUTED = profile_mod.ROLLBACK_EXECUTED
PROOF_ANCHORED = profile_mod.PROOF_ANCHORED

NODES = [{"node_id": "desk-1", "node_type": "desktop"}, {"node_id": "machine-1", "node_type": "machine"}]


def _clock_factory(start: float = 1000.0):
    tick = [start]

    def _clock() -> float:
        tick[0] += 1.0
        return tick[0]

    return _clock


def _realm_transport(requirement):
    return {"state": "active", "sandbox_id": "sb-1", "session_id": "sess-1"}


def _status_transport(sandbox_id):
    return {"graph_state": "running", "sandbox_id": sandbox_id}


def _anchored_fn(correlation_id, events):
    return {"status": "anchored", "correlation_id": correlation_id,
            "hour": "2026-12-07T00:00Z", "root": "root-deadbeef",
            "event_count": len(events), "verify_entrypoint": "anchor_position"}


def _profile(capacity="ok", **overrides) -> object:
    def by_capacity():
        if capacity == "ok":
            return {"total": 4, "used": 1}
        if capacity == "full":
            return {"total": 2, "used": 2}
        if capacity == "none":
            return None
        raise AssertionError(capacity)

    kwargs = dict(
        correlation_id="sp5-corr",
        node_id="task-1",
        capacity_provider=by_capacity,
        realm_transport=_realm_transport,
        status_transport=_status_transport,
        anchor_fn=_anchored_fn,
        clock=_clock_factory(),
    )
    kwargs.update(overrides)
    return RealmProfile(**kwargs)


def _states(profile) -> list:
    return [e["state"] for e in profile.trace]


def test_sandboxed_lifecycle_all_three_events_in_one_trace():
    p = _profile()
    placed = p.place(NODES)
    assert placed["state"] == PLACEMENT_CHECKED
    assert p.child_graph_id == "realm:sess-1"
    assert p.binding_record["parent_correlation_id"] == "sp5-corr"
    assert {n["node_type"] for n in placed["nodes"]} == {"desktop", "machine"}
    # desktop/Machine lanes are schedulable node types with attach/view states
    assert p.attach("desk-1")["state"] == LANE_ATTACHED
    assert p.view("machine-1")["state"] == LANE_VIEWING

    # checkpoint pair = joint restore point; loop forward, then roll back
    p.checkpoint("swarm-cp-1", "substrate-cp-1", snapshot={"step": 3})
    p.snapshot["step"] = 9
    rolled = p.rollback()
    assert rolled["state"] == ROLLBACK_EXECUTED
    assert p.snapshot == {"step": 3}  # state restored to the pair

    closed = p.close()
    assert closed["state"] == PROOF_ANCHORED
    assert closed["anchor_root"] == "root-deadbeef"
    assert any(str(ref).startswith("anchor:") for ref in p.proof["proof_refs"])

    # placed by capacity, looped back, closed with anchored proof — ONE trace
    states = _states(p)
    for wanted in (PLACEMENT_CHECKED, ROLLBACK_EXECUTED, PROOF_ANCHORED):
        assert wanted in states
    assert states.index(PLACEMENT_CHECKED) < states.index(ROLLBACK_EXECUTED) < states.index(PROOF_ANCHORED)
    assert [e["seq"] for e in p.trace] == list(range(len(p.trace)))
    layers = p.five_layer_trace()
    realm_states = [e["state"] for e in layers if e.get("layer") == "realm" and not e.get("absent")]
    assert PLACEMENT_CHECKED in realm_states and PROOF_ANCHORED in realm_states


def test_over_capacity_placement_rejected_and_never_over_subscribes():
    p = _profile(capacity="full")
    with pytest.raises(SwarmError) as exc:
        p.place(NODES)
    assert exc.value.code is ErrorCode.E_CAPACITY
    assert p.trace == []  # fail closed: nothing recorded, nothing subscribed


def test_missing_capacity_record_fails_closed():
    p = _profile(capacity="none")
    with pytest.raises(SwarmError) as exc:
        p.place(NODES)
    assert exc.value.code is ErrorCode.E_DEP
    assert p.trace == []
    # No provider at all is the same fail-closed path, not a silent pass.
    bare = RealmProfile(correlation_id="c", node_id="n", realm_transport=_realm_transport,
                        anchor_fn=_anchored_fn, clock=_clock_factory())
    with pytest.raises(SwarmError):
        bare.place(NODES)


def test_rollback_without_pair_and_view_of_unplaced_node_raise():
    p = _profile()
    p.place(NODES)
    with pytest.raises(SwarmError):
        p.rollback()
    with pytest.raises(SwarmError):
        p.view("ghost-node")


def test_unanchored_close_is_pending_never_fabricated():
    def _pending_fn(correlation_id, events):
        return {"status": "pending", "correlation_id": correlation_id, "root": None}

    p = _profile(anchor_fn=_pending_fn)
    p.place(NODES)
    closed = p.close()
    assert closed["state"] == profile_mod.PROOF_PENDING
    assert closed["anchor_root"] is None
    assert PROOF_ANCHORED not in _states(p)


def test_seam_law_no_direct_realm_client():
    import swarm.profiles  # noqa: F401  (package importable despite lane races)

    source = (REPO / "swarm" / "profiles" / "realm.py").read_text()
    assert "subprocess" not in source, "profile must not spawn Realm itself; transports only"
    assert "REALM_BIN" not in source
