"""W1 core (swarm/fabric.py): frontier cross-check, cost wave ordering, fabric claims."""
import pytest

from swarm import fabric, substrate_client

GRAPH = "ut-test-00000001"


class _Rig:
    """Fake substrate + runlog: records calls, answers per tool name."""

    def __init__(self, monkeypatch, replies=None, outcome=None):
        self.calls = []
        self.emits = []
        self.replies = replies or {}
        self.outcome = outcome
        monkeypatch.setattr(fabric.substrate_client, "mcp_call", self.mcp_call)
        monkeypatch.setattr(fabric.substrate_client, "mcp_call_outcome", self.mcp_call_outcome)
        monkeypatch.setattr(fabric.runlog, "emit", self.emit)

    def mcp_call(self, tool, arguments, env=None, *, surface=None):
        self.calls.append((tool, arguments, surface))
        reply = self.replies.get(tool)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def mcp_call_outcome(self, tool, arguments, env=None, *, surface=None):
        self.calls.append((tool, arguments, surface))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def emit(self, event_type, payload, **kwargs):
        self.emits.append((event_type, payload))
        return {"type": event_type, "payload": payload}


def _frontier_rig(monkeypatch, ready, health=None, extra=None):
    replies = {"graph_frontier": {"ready": list(ready), **(extra or {})},
               "graph_health": health if health is not None else {"ok": True}}
    return _Rig(monkeypatch, replies=replies)


def test_agree_is_silent(monkeypatch):
    rig = _frontier_rig(monkeypatch, ["b", "a"])
    got = fabric.check_frontier(GRAPH, ["a", "b"])
    assert got["status"] == "agree"
    assert got["fabric_ready"] == ["a", "b"]
    assert got["local_ready"] == ["a", "b"]
    assert got["drift"] is None
    assert got["health"] == {"ok": True}
    assert rig.emits == []
    assert ("graph_frontier", {"graph_id": GRAPH}, "swarm-a01-orch") in rig.calls
    assert ("graph_health", {"graph_id": GRAPH}, "swarm-a01-orch") in rig.calls


def test_planted_divergence_yields_exactly_one_drift_payload(monkeypatch):
    rig = _frontier_rig(monkeypatch, ["a", "c"])
    got = fabric.check_frontier(GRAPH, ["a", "b"])
    assert got["status"] == "drift"
    assert got["fabric_ready"] == ["a", "c"]
    assert got["local_ready"] == ["a", "b"]
    assert len(rig.emits) == 1
    event_type, payload = rig.emits[0]
    assert event_type == "stage.drift"
    assert payload["fabric_ready"] == ["a", "c"]
    assert payload["local_ready"] == ["a", "b"]
    assert got["drift"] == payload


def test_drift_payload_merges_reply_drift_section(monkeypatch):
    rig = _frontier_rig(monkeypatch, ["a"], extra={"drift": {"note": "fabric ahead"}})
    got = fabric.check_frontier(GRAPH, ["b"])
    assert got["status"] == "drift"
    assert got["drift"] == {"note": "fabric ahead", "fabric_ready": ["a"], "local_ready": ["b"]}
    assert len(rig.emits) == 1


def test_drift_emit_is_guarded_fail_open(monkeypatch):
    rig = _frontier_rig(monkeypatch, ["a"])

    def boom(*args, **kwargs):
        raise RuntimeError("runlog down")

    monkeypatch.setattr(fabric.runlog, "emit", boom)
    got = fabric.check_frontier(GRAPH, ["b"])  # must not raise
    assert got["status"] == "drift"
    assert rig.emits == []


def test_fabric_absent_without_raise(monkeypatch):
    rig = _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": None})
    got = fabric.check_frontier(GRAPH, ["a"])
    assert got == {"status": "fabric-absent", "fabric_ready": [], "local_ready": ["a"],
                   "drift": None, "health": {}}
    assert rig.emits == []


def test_fabric_error_is_fabric_absent_without_raise(monkeypatch):
    _Rig(monkeypatch, replies={"graph_frontier": RuntimeError("boom"), "graph_health": RuntimeError("boom")})
    got = fabric.check_frontier(GRAPH, ["a"])
    assert got["status"] == "fabric-absent"


def test_cost_reorder_puts_recorded_long_pole_first_with_source_tags():
    estimates = {"short": {"seconds": 10, "source": "recorded"},
                 "long": {"seconds": 600, "source": "recorded"}}
    ordered, predicted = fabric.order_wave(["short", "long", "missing"], estimates)
    assert ordered == ["long", "missing", "short"]
    assert predicted == 600
    assert fabric.estimate_for("long", estimates) == {"seconds": 600, "source": "recorded"}
    assert fabric.estimate_for("missing", estimates) == {"seconds": 300, "source": "default"}


def test_predicted_makespan_is_max_and_ties_keep_input_order():
    estimates = {"x": {"seconds": 5, "source": "recorded"}, "y": {"seconds": 42, "source": "recorded"},
                 "a": {"seconds": 100, "source": "recorded"}, "b": {"seconds": 100, "source": "recorded"}}
    assert fabric.order_wave(["x", "y"], estimates)[1] == 42
    assert fabric.order_wave(["a", "b"], estimates)[0] == ["a", "b"]
    assert fabric.order_wave([], estimates) == ([], 0)


def test_claim_absent_vs_ok_vs_refused(monkeypatch):
    rig = _Rig(monkeypatch)
    rig.outcome = substrate_client.Outcome("off")
    assert fabric.claim_via_fabric(GRAPH, "n1", "s1") == {"status": "absent"}
    rig.outcome = substrate_client.Outcome("ok", {"lease": {"lease_id": "L1"}})
    assert fabric.claim_via_fabric(GRAPH, "n1", "s1") == {"status": "ok"}
    assert ("graph_claim", {"graph_id": GRAPH, "node_id": "n1", "session_id": "s1"}, "swarm-a01-orch") in rig.calls
    rig.outcome = substrate_client.Outcome("refused", None, "no token")
    assert fabric.claim_via_fabric(GRAPH, "n1", "s1") == {"status": "refused"}


def test_claim_never_raises(monkeypatch):
    rig = _Rig(monkeypatch)
    rig.outcome = RuntimeError("boom")
    assert fabric.claim_via_fabric(GRAPH, "n1", "s1") == {"status": "absent"}
    assert rig.emits == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
