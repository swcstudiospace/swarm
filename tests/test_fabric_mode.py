"""Phase 5 E1 (SPE-47421): load-bearing fabric mode — gated tee + gated leases.

Named verification: unit tests for both surfaces in gated and ungated
modes (refusal/parking typed, never silent); a Substrate-down
integration test showing a gated run parks and an ungated run
annotates, each producing distinguishable records.
"""

from __future__ import annotations

import os
import sys

import pytest

from swarm import runlog, substrate_lease, substrate_tee
from swarm.errors import ErrorCode
from swarm.fabric_mode import FabricGate, FabricParked, fabric_required

CORR = "corr-e1"
RECORD = {"type": "task.transition", "source": "A01@orch", "correlation_id": CORR, "task_id": "T1", "msg_id": "m1", "payload": {}}

_PINNED = {k: v for k, v in sys.modules.items() if k == "swarm" or k.startswith("swarm.")}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k, v in _PINNED.items():
        monkeypatch.setitem(sys.modules, k, v)
    for k in [k for k in os.environ if k.startswith(("SUBSTRATE_", "SWARM_"))]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    yield tmp_path


def _records(tmp_path, event_type):
    return runlog.read_events(state_dir=tmp_path / ".swarm", event_type=event_type)


def _gate(tmp_path, required, **kw):
    return FabricGate(env={}, required=required, state_dir=tmp_path / ".swarm", **kw)


# --- mode resolution -------------------------------------------------------


def test_mode_from_env(monkeypatch):
    assert fabric_required({}) is False
    assert fabric_required({"SWARM_FABRIC_REQUIRED": "1"}) is True
    assert fabric_required({"SWARM_FABRIC_REQUIRED": "true"}) is True
    assert fabric_required({"SWARM_FABRIC_REQUIRED": "0"}) is False
    assert FabricGate(env={"SWARM_FABRIC_REQUIRED": "1"}).required is True
    assert FabricGate(env={}, required=True).required is True


# --- tee surface -------------------------------------------------------------


def test_tee_acknowledged_proceeds_both_modes(tmp_path):
    for required in (True, False):
        gate = _gate(tmp_path, required, tee_fn=lambda rec, root, env=None: True)
        out = gate.tee_critical(RECORD)
        assert out.acknowledged and not out.parked and not out.annotated and out.finding is None
    assert _records(tmp_path, "fabric.parked") == []
    assert _records(tmp_path, "fabric.annotated") == []


def test_tee_unacknowledged_gated_parks_typed_never_silent(tmp_path):
    gate = _gate(tmp_path, True, tee_fn=lambda rec, root, env=None: False)
    out = gate.tee_critical(RECORD)
    assert not out.acknowledged and out.parked and not out.annotated
    assert out.finding is not None and out.finding.surface == "tee" and out.finding.parked
    parked = _records(tmp_path, "fabric.parked")
    assert len(parked) == 1 and parked[0]["payload"]["surface"] == "tee"
    assert substrate_tee.kind_for("fabric.parked") == "warning"


def test_tee_unacknowledged_ungated_annotates_and_proceeds(tmp_path):
    gate = _gate(tmp_path, False, tee_fn=lambda rec, root, env=None: False)
    out = gate.tee_critical(RECORD)
    assert not out.acknowledged and not out.parked and out.annotated
    annotated = _records(tmp_path, "fabric.annotated")
    assert len(annotated) == 1 and annotated[0]["payload"]["parked"] is False
    assert substrate_tee.kind_for("fabric.annotated") == "note"
    assert _records(tmp_path, "fabric.parked") == []


def test_require_tee_raises_fabric_parked_with_code(tmp_path):
    gate = _gate(tmp_path, True, tee_fn=lambda rec, root, env=None: False)
    with pytest.raises(FabricParked) as excinfo:
        gate.require_tee(RECORD)
    assert excinfo.value.code == ErrorCode.E_DEP
    assert excinfo.value.finding.surface == "tee"


def test_tee_raising_transport_counts_as_unacknowledged(tmp_path):
    def boom(rec, root, env=None):
        raise RuntimeError("transport exploded")

    out = _gate(tmp_path, True, tee_fn=boom).tee_critical(RECORD)
    assert out.parked and out.finding is not None


# --- lease surface -----------------------------------------------------------


def _claim_fn(status, reason=""):
    def fn(agent_id, graph_id, node_id, *, ttl_s, workspace, env=None):
        lease = object() if status == substrate_lease.HELD else None
        # claim_node returns a Lease only when held; a sentinel is enough here
        return substrate_lease.Claim(status, reason=reason), (lease if status == substrate_lease.HELD else None)  # type: ignore[return-value]

    return fn


def test_lease_held_proceeds_both_modes(tmp_path):
    for required in (True, False):
        out = _gate(tmp_path, required, claim_fn=_claim_fn(substrate_lease.HELD)).acquire_lease(
            "A01", "ut-abc-12345678", "T1", ttl_s=900
        )
        assert out.dispatch and not out.parked and out.finding is None


@pytest.mark.parametrize("status", [substrate_lease.UNLEASED, substrate_lease.OFF, substrate_lease.BUSY])
def test_lease_unanswered_gated_parks(tmp_path, status):
    out = _gate(tmp_path, True, claim_fn=_claim_fn(status, "no answer")).acquire_lease(
        "A01", "ut-abc-12345678", "T1", ttl_s=900
    )
    assert out.parked and not out.dispatch
    assert out.finding is not None and out.finding.surface == "lease" and out.finding.reason == status
    assert len(_records(tmp_path, "fabric.parked")) == 1


@pytest.mark.parametrize("status", [substrate_lease.UNLEASED, substrate_lease.OFF])
def test_lease_unanswered_ungated_annotates_and_dispatches(tmp_path, status):
    out = _gate(tmp_path, False, claim_fn=_claim_fn(status, "no answer")).acquire_lease(
        "A01", "ut-abc-12345678", "T1", ttl_s=900
    )
    assert not out.parked and out.annotated and out.dispatch  # historic fail-open semantics preserved
    assert len(_records(tmp_path, "fabric.annotated")) == 1
    assert _records(tmp_path, "fabric.parked") == []


@pytest.mark.parametrize("status", [substrate_lease.DENIED, substrate_lease.REFUSED])
def test_lease_answered_refusal_blocks_dispatch_both_modes_not_parked(tmp_path, status):
    for required in (True, False):
        out = _gate(tmp_path, required, claim_fn=_claim_fn(status, "server said no")).acquire_lease(
            "A01", "ut-abc-12345678", "T1", ttl_s=900
        )
        assert not out.parked and not out.dispatch and out.annotated
        assert out.finding is not None and out.finding.reason == status


def test_require_lease_raises_fabric_parked(tmp_path):
    gate = _gate(tmp_path, True, claim_fn=_claim_fn(substrate_lease.UNLEASED, "substrate unreachable"))
    with pytest.raises(FabricParked) as excinfo:
        gate.require_lease("A01", "ut-abc-12345678", "T1", ttl_s=900)
    assert excinfo.value.code == ErrorCode.E_DEP and excinfo.value.finding.surface == "lease"


# --- Substrate-down integration ----------------------------------------------


def test_substrate_down_gated_parks_ungated_annotates_distinguishable_records(tmp_path):
    """Real surfaces, no fakes: env={} means Substrate is off/down.

    The real tee returns False (off) and the real claim_node returns OFF,
    so a gated run parks on both surfaces while an ungated run annotates
    and proceeds — and the two runs leave distinguishable records.
    """
    state = tmp_path / ".swarm"
    gated = FabricGate(env={}, required=True, state_dir=state)
    tee_out = gated.tee_critical(RECORD)
    assert tee_out.parked and tee_out.finding is not None and tee_out.finding.reason == "off"
    lease_out = gated.acquire_lease("A01", "ut-abc-12345678", "T1", ttl_s=900)
    assert lease_out.parked and lease_out.claim.status == substrate_lease.OFF

    ungated = FabricGate(env={}, required=False, state_dir=state)
    tee_out2 = ungated.tee_critical(RECORD)
    assert not tee_out2.parked and tee_out2.annotated
    lease_out2 = ungated.acquire_lease("A01", "ut-abc-12345678", "T1", ttl_s=900)
    assert not lease_out2.parked and lease_out2.annotated and lease_out2.dispatch

    parked = _records(tmp_path, "fabric.parked")
    annotated = _records(tmp_path, "fabric.annotated")
    assert len(parked) == 2 and {r["payload"]["surface"] for r in parked} == {"tee", "lease"}
    assert all(r["payload"]["parked"] is True for r in parked)
    assert len(annotated) == 2 and {r["payload"]["surface"] for r in annotated} == {"tee", "lease"}
    assert all(r["payload"]["parked"] is False for r in annotated)
    # Distinguishable on the closed vocabulary too: warning vs note.
    assert substrate_tee.kind_for("fabric.parked") != substrate_tee.kind_for("fabric.annotated")
