"""swarm.loop_trace: five-layer trace assembly (X10 wave 1). Pure; no I/O."""

import pytest

from swarm import loop_trace
from swarm.errors import SwarmError


def _rec(state, seq=None, **kw):
    rec = {"state": state}
    if seq is not None:
        rec["seq"] = seq
    rec.update(kw)
    return rec


def test_all_five_layers_assemble_in_ledger_order():
    entries = loop_trace.trace_for_node(
        "corr-1",
        "node-1",
        ultrathink=[_rec("active", seq=3, origin="phase_state", at="t3")],
        swarm=[_rec("dispatched", seq=1, origin="runlog", at="t1")],
        workbook=[_rec("check-passed", seq=2, origin="task-notes", at="t2")],
        realm=[_rec("reconciling", seq=4, origin="poll", at="t4")],
        pstack=[_rec("host-up", seq=0, origin="host", at="t0")],
    )
    assert [e["seq"] for e in entries] == [0, 1, 2, 3, 4]
    assert [e["layer"] for e in entries] == ["pstack", "swarm", "workbook", "ultrathink", "realm"]
    assert all(e.get("absent") is not True for e in entries)
    assert all("seq_proxy" not in e for e in entries)
    for e in entries:
        assert {"layer", "origin", "state", "at", "seq"} <= set(e)


def test_swarm_local_only_marks_other_layers_absent():
    entries = loop_trace.trace_for_node(
        "corr-2",
        "node-2",
        swarm=[{"to": "running", "ts": "t1", "source": "runlog"}],
    )
    present = [e for e in entries if not e.get("absent")]
    missing = [e for e in entries if e.get("absent") is True]
    assert len(present) == 1
    assert present[0]["layer"] == "swarm"
    assert present[0]["state"] == "running"
    assert present[0]["seq_proxy"] is True
    assert present[0]["seq"] == 0  # local runlog file order
    assert [e["layer"] for e in missing] == ["ultrathink", "workbook", "realm", "pstack"]
    assert all(e["reason"] for e in missing)
    assert all("state" not in e and "seq" not in e for e in missing)


def test_empty_node_returns_all_absent_not_error():
    entries = loop_trace.trace_for_node("corr-3", "node-3")
    assert len(entries) == 5
    assert [e["layer"] for e in entries] == list(loop_trace.LAYERS)
    assert all(e["absent"] is True and e["reason"] for e in entries)


def test_bad_ids_fail_closed():
    with pytest.raises(SwarmError):
        loop_trace.trace_for_node("", "node-1")
    with pytest.raises(SwarmError):
        loop_trace.trace_for_node("corr-1", "  ")
