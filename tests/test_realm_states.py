"""X8: Realm state interop — Swarm-side dialect mapping + supervisor poll.

Fixtures over the injectable `StatusTransport` seam prove the contract without a
Realm daemon (live daemon + MCP `status` is UAT, not claimed here):

- the dialect table (`X8MAPPING_VERSION = 1`) maps every worktree GraphState and
  every lifecycle state in `_KNOWN_STATES` to a lane-record state, and the
  whole-table fixture FAILS on any unmapped state (prompt requirement);
- `conflicted` (and `reconciling`) poll as `waiting` and yield a waiting-on-realm
  candidacy with the raw Realm state attached;
- an unmapped state records as `unknown` with the raw state attached — never
  silently dropped.
"""

import pytest

from swarm import realm
from swarm.errors import ErrorCode, SwarmError


def _transport_for(raw_answer):
    """Injectable StatusTransport fixture returning one raw Realm answer."""
    def _transport(sandbox_id):
        assert isinstance(sandbox_id, str) and sandbox_id.strip()
        return dict(raw_answer)
    return _transport


def test_mapping_version_pinned():
    assert realm.X8MAPPING_VERSION == 1


def test_whole_table_covers_every_graph_and_lifecycle_state():
    universe = set(realm.REALM_GRAPH_STATES) | set(realm._KNOWN_STATES)
    assert set(realm.REALM_STATE_TO_LANE) == universe


def test_whole_table_maps_every_state_correctly():
    for raw, expected in realm.REALM_STATE_TO_LANE.items():
        poll = realm.poll_lane_state("sbx-1", status_transport=_transport_for({"graph_state": raw}))
        assert poll["lane_state"] == expected, raw
        assert poll["realm_state"] == raw, raw
        assert poll["mapping_version"] == realm.X8MAPPING_VERSION == 1
        # lifecycle-keyed answers map identically (the Resolver's key family)
        lifecycle_poll = realm.poll_lane_state("sbx-1", status_transport=_transport_for({"state": raw}))
        assert lifecycle_poll["lane_state"] == expected, raw


def test_whole_table_has_no_silent_unknown():
    # Any unmapped entry FAILS this fixture: only `disconnected` (no daemon
    # answer) may read as unknown; every other state must map somewhere real.
    unknowns = sorted(s for s, lane in realm.REALM_STATE_TO_LANE.items() if lane == realm.LANE_UNKNOWN)
    assert unknowns == ["disconnected"]


def test_conflicted_yields_waiting_on_realm_candidacy_with_state_attached():
    poll = realm.poll_lane_state("sbx-9", status_transport=_transport_for({"graph_state": "conflicted"}))
    assert poll["lane_state"] == "waiting"
    assert poll["realm_state"] == "conflicted"
    assert poll["waiting_on_realm"] is True
    candidate = realm.waiting_on_realm_candidate(poll)
    assert candidate is not None
    assert candidate["kind"] == realm.WAIT_REALM_KIND == "realm"
    assert candidate["detail"]["reason"] == realm.WAITING_ON_REALM == "waiting-on-realm"
    assert candidate["detail"]["sandbox_id"] == "sbx-9"
    assert candidate["detail"]["realm_state"] == "conflicted"
    assert candidate["detail"]["lane_state"] == "waiting"


def test_reconciling_yields_waiting_on_realm_candidacy():
    poll = realm.poll_lane_state("sbx-9", status_transport=_transport_for({"graph_state": "reconciling"}))
    assert poll["lane_state"] == "waiting"
    assert poll["waiting_on_realm"] is True
    candidate = realm.waiting_on_realm_candidate(poll)
    assert candidate is not None
    assert candidate["detail"]["realm_state"] == "reconciling"


def test_steady_states_yield_no_candidacy():
    for raw in ("queued", "running", "waiting", "paused", "failed", "completed"):
        poll = realm.poll_lane_state("sbx-1", status_transport=_transport_for({"graph_state": raw}))
        assert poll["waiting_on_realm"] is False, raw
        assert realm.waiting_on_realm_candidate(poll) is None, raw


def test_unmapped_state_records_unknown_never_dropped():
    raw = "bogus_future_state_xyz"
    poll = realm.poll_lane_state("sbx-1", status_transport=_transport_for({"graph_state": raw}))
    assert poll["lane_state"] == realm.LANE_UNKNOWN == "unknown"
    assert poll["realm_state"] == raw  # attached, never silently dropped
    assert poll["waiting_on_realm"] is False
    assert poll["mapping_version"] == 1
    assert realm.waiting_on_realm_candidate(poll) is None


def test_unreachable_transport_records_unknown_with_error():
    def _boom(sandbox_id):
        raise realm.RealmUnavailable("daemon absent")
    poll = realm.poll_lane_state("sbx-1", status_transport=_boom)
    assert poll["lane_state"] == "unknown"
    assert poll["realm_state"] is None
    assert "error" in poll


def test_poll_rejects_bad_sandbox_id():
    with pytest.raises(SwarmError) as excinfo:
        realm.poll_lane_state("  ", status_transport=_transport_for({"graph_state": "running"}))
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_default_status_transport_uses_argv_list_never_shell(monkeypatch):
    monkeypatch.setenv("REALM_BIN", "/definitely/not/here/realm-xyz")
    with pytest.raises(realm.RealmUnavailable):
        realm.default_status_transport("sbx-1")
