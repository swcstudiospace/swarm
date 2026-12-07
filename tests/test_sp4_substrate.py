"""SP-4 substrate profile: fabric-driven planning, steering, lease rights."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from swarm import cross_project_corpus, fabric, lease_contract  # noqa: E402

_spec = importlib.util.spec_from_file_location("sp4_substrate", ROOT / "swarm" / "profiles" / "substrate.py")
assert _spec is not None and _spec.loader is not None
substrate = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("sp4_substrate", substrate)
_spec.loader.exec_module(substrate)

F = substrate.FRONTIER_OBSERVED
S = substrate.STEERING_RECEIVED
LA = substrate.LEASE_ACQUIRED
LC = substrate.LEASE_CONTESTED
CT = substrate.CHECKPOINT_TAKEN
PA = substrate.PLAN_ADJUSTED_BY_SIGNAL


def _drift(monkeypatch, local, fabric_ready):
    def fake(graph_id, local_ready_ids, env=None):
        return {"status": "drift", "fabric_ready": sorted(fabric_ready), "local_ready": sorted(local),
                "drift": {"fabric_ready": sorted(fabric_ready), "local_ready": sorted(local)}, "health": {}}

    def fake_agree(graph_id, local_ready_ids, env=None):
        return {"status": "agree", "fabric_ready": sorted(local), "local_ready": sorted(local), "drift": None, "health": {}}

    monkeypatch.setattr(fabric, "check_frontier", fake if fabric_ready != local else fake_agree)


def _no_corpus(monkeypatch):
    monkeypatch.setattr(cross_project_corpus, "fetch_corpus",
                        lambda env=None, **kw: {"available": False, "samples": {}, "provenance": {}})


def test_frontier_drift_changes_wave_and_cites_signal(monkeypatch):
    _drift(monkeypatch, ["a", "b"], ["a", "c"])
    _no_corpus(monkeypatch)
    estimates = {"a": {"seconds": 10, "source": "recorded"},
                 "b": {"seconds": 100, "source": "recorded"},
                 "c": {"seconds": 50, "source": "recorded"}}
    record = substrate.plan_wave("g1", ["a", "b"], estimates)
    # Local-only order would be [b, a]; fabric drift drops b and adds c -> [c, a].
    assert record["local_order"] == ["b", "a"]
    assert record["order"] == ["c", "a"]
    assert record["fabric_ready"] == ["a", "c"]
    assert record["states"][0] == F
    assert PA in record["states"]
    signals = record["signals"]
    assert len(signals) == 1 and signals[0]["kind"] == "frontier-drift"
    assert signals[0]["fabric_ready"] == ["a", "c"]
    assert signals[0]["local_ready"] == ["a", "b"]


def test_corpus_medians_change_wave_order_and_cite(monkeypatch):
    _drift(monkeypatch, ["a", "b"], ["a", "b"])
    monkeypatch.setattr(cross_project_corpus, "fetch_corpus",
                        lambda env=None, **kw: {"available": True,
                                                "samples": {"docs": [{"seconds": 500.0}, {"seconds": 600.0}, {"seconds": 700.0}]},
                                                "provenance": {"docs": {"corpus_n": 3, "projects": {}}}})
    estimates = {"a": {"seconds": 100, "source": "recorded"}, "b": {"seconds": 10, "source": "recorded"}}
    record = substrate.plan_wave("g1", ["a", "b"], estimates, archetypes={"b": "docs"})
    assert record["local_order"] == ["a", "b"]
    assert record["order"] == ["b", "a"]  # corpus median 600 > local 100
    assert PA in record["states"]
    kinds = [signal["kind"] for signal in record["signals"]]
    assert "corpus" in kinds
    citation = record["signals"][kinds.index("corpus")]["citations"][0]
    assert citation["node_id"] == "b" and citation["archetype"] == "docs" and citation["seconds"] == 600.0


def test_fabric_absent_keeps_local_order_and_adjusts_nothing(monkeypatch):
    monkeypatch.setattr(fabric, "check_frontier",
                        lambda graph_id, local, env=None: {"status": "fabric-absent", "fabric_ready": [],
                                                           "local_ready": sorted(local), "drift": None, "health": {}})
    _no_corpus(monkeypatch)
    record = substrate.plan_wave("g1", ["a", "b"], {"a": {"seconds": 5}, "b": {"seconds": 50}})
    assert record["order"] == record["local_order"] == ["b", "a"]
    assert record["states"] == [F]
    assert record["signals"] == []


def test_steering_prioritise_and_drop_cite_commands(monkeypatch):
    _drift(monkeypatch, ["a", "b"], ["a", "b"])
    _no_corpus(monkeypatch)
    record = substrate.plan_wave("g1", ["a", "b"], {"a": {"seconds": 50}, "b": {"seconds": 10}})
    assert record["order"] == ["a", "b"]
    steered = substrate.apply_steering(record, [
        {"id": "steer-1", "op": "prioritize", "task_id": "b", "source": "fabric"},
        {"id": "steer-2", "op": "drop", "task_id": "a", "source": "fabric"},
    ])
    assert steered["order"] == ["b"]
    assert S in steered["states"] and PA in steered["states"]
    steering = [s for s in steered["signals"] if s["kind"] == "steering"]
    assert [s["id"] for s in steering] == ["steer-1", "steer-2"]
    assert steered["predicted_makespan_s"] == 10  # drop recomputed the makespan


def test_steering_invalid_batch_rejected_without_touching_record(monkeypatch):
    _drift(monkeypatch, ["a", "b"], ["a", "b"])
    _no_corpus(monkeypatch)
    record = substrate.plan_wave("g1", ["a", "b"], {"a": {"seconds": 50}, "b": {"seconds": 10}})
    before = (list(record["order"]), list(record["states"]), list(record["signals"]))
    for bad in ([{"id": "x", "op": "teleport", "task_id": "a"}],
                [{"op": "prioritize", "task_id": "a"}],            # missing id
                [{"id": "x", "op": "prioritize"}],                  # missing task_id
                [{"id": "x", "op": "reorder", "order": "ab"}],     # non-list order
                [{"id": "  ", "op": "drop", "task_id": "a"}]):
        with pytest.raises(substrate.SteeringError):
            substrate.apply_steering(record, bad)
    assert (list(record["order"]), list(record["states"]), list(record["signals"])) == before


def test_lease_contention_two_sessions_one_lane_no_double_drive():
    index: dict = {}
    client_a = substrate.build_client(substrate.IndexTransport(index))
    client_b = substrate.build_client(substrate.IndexTransport(index))
    session_a = substrate.LaneSession("lane-1", "sess-a", client_a)
    session_b = substrate.LaneSession("lane-1", "sess-b", client_b)
    assert session_a.acquire() == LA
    assert session_b.acquire() == LC
    assert session_a.states == [LA]
    assert session_b.states == [LC]
    assert session_a.can_drive is True
    assert session_b.can_drive is False
    assert session_a.drive(lambda: "drove") == "drove"
    with pytest.raises(substrate.NotDriving):
        session_b.drive(lambda: "drove")
    with pytest.raises(substrate.NotDriving):
        session_b.checkpoint({"progress": 0.1})
    assert session_a.checkpoints == [] and session_b.checkpoints == []


def test_lease_loss_stops_driving_fail_closed():
    index: dict = {}
    client = substrate.build_client(substrate.IndexTransport(index))
    session = substrate.LaneSession("lane-1", "sess-a", client)
    assert session.acquire() == LA
    assert session.checkpoint({"progress": 0.5})["seq"] == 1
    assert session.heartbeat() is True
    # A foreign takeover replaces the index holder; the next beat is refused.
    index["lane-1"] = {"session_id": "foreign", "lease_id": "foreign:1", "ttl_seconds": 900}
    assert session.heartbeat() is False
    assert session.lost is True
    assert session.can_drive is False
    with pytest.raises(substrate.LeaseLost):
        session.drive(lambda: "drove")
    with pytest.raises(substrate.LeaseLost):
        session.checkpoint({"progress": 0.6})
    assert len(session.checkpoints) == 1  # nothing recorded after the loss


def test_checkpoint_is_loop_citizen_under_lease_rights():
    index: dict = {}
    client = substrate.build_client(substrate.IndexTransport(index))
    session = substrate.LaneSession("lane-1", "sess-a", client)
    with pytest.raises(substrate.NotDriving):
        session.checkpoint({"progress": 0.1})  # no lease: no citizenship
    assert session.acquire() == LA
    first = session.checkpoint({"progress": 0.25})
    second = session.checkpoint({"progress": 0.5})
    assert first["lane"] == "lane-1" and first["session_id"] == "sess-a"
    assert first["lease_id"] and first["rights"] == "index-lease:" + first["lease_id"]
    assert first["loop_citizen"] is True and first["state"] == {"progress": 0.25}
    assert (first["seq"], second["seq"]) == (1, 2)
    assert first["lease_id"] == second["lease_id"]
    assert CT in session.states


def test_release_hands_the_lane_to_the_next_session():
    index: dict = {}
    client_a = substrate.build_client(substrate.IndexTransport(index))
    client_b = substrate.build_client(substrate.IndexTransport(index))
    session_a = substrate.LaneSession("lane-1", "sess-a", client_a)
    session_b = substrate.LaneSession("lane-1", "sess-b", client_b)
    assert session_a.acquire() == LA
    assert session_b.acquire() == LC
    assert session_a.release() is True
    assert session_a.can_drive is False
    assert session_b.acquire() == LA
    assert session_b.drive(lambda: "drove") == "drove"


def test_build_client_without_transport_surfaces_e_dep():
    # swarm.substrate_lease exposes no generic (op, payload) -> dict transport
    # (verified by grep), so the factory honestly surfaces E-DEP.
    with pytest.raises(lease_contract.LeaseError) as excinfo:
        substrate.build_client()
    assert excinfo.value.code == "E-DEP"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
