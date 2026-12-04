"""`waiting_reason` on every waiting run row of `swarm.live.v1`, plus the pool `stall_verdict`.

Fossil replay: a fossil-like live doc (11 bare `waiting` runs, no reasons, no `wait_kind`) loaded through
`build_snapshot` must still emit a reason for every waiting run (the documented `capacity`/`unclassified`
fallback) and must compute a verdict from the fixture reasons.
"""
import pytest

from swarm.schema import load_schema, validate
from swarm.telemetry import build_snapshot


def _row(run_id, state, *, state_elapsed_s=3600.0, **extra):
    row = {"run_id": run_id, "task_id": run_id.rsplit(".a", 1)[0], "agent": "a05-backend", "state": state,
           "attempt": 1, "elapsed_s": state_elapsed_s, "state_elapsed_s": state_elapsed_s,
           "since_activity_s": None, "stalled": False, "activity": None, "tool_calls": 0, "last_tool": None,
           "parent": None, "handover_in": None, "handover_out": None, "error": None}
    row.update(extra)
    return row


def _snapshot(rows):
    return build_snapshot(rows, correlation_id="corr-fossil", seq=1, updated_wall=1_700_000_000.0, elapsed_s=10.0,
                          max_parallel=4, effective_parallel=2, degraded=None)


@pytest.fixture(autouse=True)
def _default_stall_threshold(monkeypatch):
    monkeypatch.delenv("SWARM_POOL_STALL_S", raising=False)  # default 600s; fixtures wait 3600s


def test_fossil_replay_bare_waiting_runs_gain_fallback_reason_and_stalled_verdict():
    doc = _snapshot([_row(f"T{i}.a1", "waiting") for i in range(11)])
    assert validate(doc, load_schema("swarm.live.v1")) == []
    waiting = [r for r in doc["runs"] if r["state"] == "waiting"]
    assert len(waiting) == 11
    for run in waiting:  # no bare waiting: every row carries a reason
        assert run["waiting_reason"] == {"kind": "capacity", "detail": {"reason": "unclassified"}}
    assert doc["pool"]["stalled"] is True and doc["pool"]["stall_reason"] == "waiting_no_running"
    assert doc["pool"]["stall_verdict"] == "stalled"  # the fallback kind is not a legitimate hold


def test_held_verdict_when_every_waiting_run_is_open_htil():
    rows = [_row(f"T{i}.a1", "waiting",
                 waiting_reason={"kind": "htil", "detail": {"id": f"HTIL-{i}", "sla_burn_pct": 10.0}}) for i in range(11)]
    doc = _snapshot(rows)
    assert doc["pool"]["stall_verdict"] == "held"
    assert all(r["waiting_reason"]["kind"] == "htil" for r in doc["runs"])


def test_held_verdict_for_gate_on_open_htil_but_stalled_for_closed_gate():
    held = _snapshot([_row("T1.a1", "waiting",
                           waiting_reason={"kind": "gate", "detail": {"gate": "G-2", "age_s": 700.0, "open_htil": True}})])
    assert held["pool"]["stall_verdict"] == "held"
    closed = _snapshot([_row("T1.a1", "waiting",
                             waiting_reason={"kind": "gate", "detail": {"gate": "G-2", "age_s": 700.0}})])
    assert closed["pool"]["stall_verdict"] == "stalled"


def test_one_non_held_reason_makes_the_verdict_stalled():
    rows = [_row("T1.a1", "waiting", waiting_reason={"kind": "htil", "detail": {"id": "HTIL-1"}}),
            _row("T2.a1", "waiting", waiting_reason={"kind": "lease", "detail": {"holder": "bot-01"}})]
    assert _snapshot(rows)["pool"]["stall_verdict"] == "stalled"


def test_wait_kind_derivation_and_no_reason_off_waiting():
    doc = _snapshot([_row("T1.a1", "waiting", wait_kind="dependency", deps=["T0.a1"]),
                     _row("T2.a1", "waiting", wait_kind="input"),
                     _row("T3.a1", "running")])
    by_id = {r["run_id"]: r for r in doc["runs"]}
    assert by_id["T1.a1"]["waiting_reason"] == {"kind": "deps", "detail": {"blocking": ["T0.a1"]}}
    assert by_id["T2.a1"]["waiting_reason"] == {"kind": "input", "detail": {}}
    assert "waiting_reason" not in by_id["T3.a1"]  # present iff state == waiting
    assert doc["pool"]["stall_verdict"] is None  # a running run means the pool is not stalled
