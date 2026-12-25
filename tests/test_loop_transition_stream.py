"""U11: the Python emitter contract the Phoenix channel reader depends on.

`swarm.loop_contract.emit_transition` (default sink) is the single emission
path for `loop.transition` events: one runlog record per emit in
``events.jsonl`` with a per-ledger monotonic ``payload.seq``. The Elixir
`LoopTransitionChannel` tails that same file and cursors on ``seq`` — this
suite pins the shape it consumes (no second writer is added by U11).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarm import loop_contract
from swarm.runlog import read_events


@pytest.fixture(autouse=True)
def _default_sink():
    previous = loop_contract._sink
    loop_contract.set_sink(None)
    yield
    loop_contract.set_sink(previous)


def _emit_two(state_dir: str) -> tuple[dict, dict]:
    ev1 = loop_contract.emit_transition(
        table="swarm.taskstore", entity_kind="task", entity_id="T",
        frm="CREATED", to="VALIDATED", state_dir=state_dir)
    ev2 = loop_contract.emit_transition(
        table="swarm.taskstore", entity_kind="task", entity_id="T",
        frm="VALIDATED", to="PLANNED", state_dir=state_dir)
    assert ev1 is not None and ev2 is not None
    return ev1, ev2


def test_default_sink_writes_one_loop_transition_record_per_emit(tmp_path):
    state_dir = str(tmp_path)
    ev1, ev2 = _emit_two(state_dir)

    lines = [json.loads(line) for line in
             Path(state_dir, "events.jsonl").read_text().splitlines() if line.strip()]
    # Single emission path: exactly one record per emit, no double-write.
    assert len(lines) == 2
    assert [r["type"] for r in lines] == ["loop.transition", "loop.transition"]
    assert [r["source"] for r in lines] == ["swarm.loop_contract"] * 2
    # The reconnect cursor: payload.seq is a per-ledger monotonic integer.
    assert [r["payload"]["seq"] for r in lines] == [ev1["seq"], ev2["seq"]] == [1, 2]
    assert all(r["payload"]["kind"] == "transition" for r in lines)
    assert all(isinstance(r["payload"]["seq"], int) for r in lines)


def test_read_events_round_trips_the_streamed_records(tmp_path):
    state_dir = str(tmp_path)
    _emit_two(state_dir)

    records = read_events(event_type="loop.transition", state_dir=state_dir)
    assert [r["payload"]["seq"] for r in records] == [1, 2]
    assert [(r["payload"]["from"], r["payload"]["to"]) for r in records] == [
        ("CREATED", "VALIDATED"), ("VALIDATED", "PLANNED")]


def test_seq_continues_across_processes_writing_one_ledger(tmp_path):
    """Each script run is a new process; a restarted count would fall behind the channel cursor and be dropped."""
    state_dir = str(tmp_path)
    emit = (
        "import sys; from swarm import loop_contract as lc; "
        "lc.emit_transition(table='swarm.taskstore', entity_kind='task', entity_id=sys.argv[2], "
        "frm='CREATED', to='VALIDATED', state_dir=sys.argv[1])"
    )
    for name in ("A", "B", "C"):
        subprocess.run([sys.executable, "-c", emit, state_dir, name],
                       cwd=Path(__file__).resolve().parents[1], check=True)
    _emit_two(state_dir)

    seqs = [r["payload"]["seq"] for r in read_events(event_type="loop.transition", state_dir=state_dir)]
    assert seqs == [1, 2, 3, 4, 5]


def test_a_missing_counter_is_seeded_from_the_ledger(tmp_path):
    state_dir = str(tmp_path)
    _emit_two(state_dir)
    Path(state_dir, "events.jsonl.seq").unlink()

    ev = loop_contract.emit_transition(
        table="swarm.taskstore", entity_kind="task", entity_id="U",
        frm="CREATED", to="VALIDATED", state_dir=state_dir)
    assert ev is not None and ev["seq"] == 3


def _emit_one(state_dir: str, entity: str) -> dict:
    ev = loop_contract.emit_transition(
        table="swarm.taskstore", entity_kind="task", entity_id=entity,
        frm="CREATED", to="VALIDATED", state_dir=state_dir)
    assert ev is not None
    return ev


def test_an_unreadable_counter_is_replaced_whole(tmp_path):
    counter = tmp_path / "events.jsonl.seq"
    counter.write_text("garbage-longer-than-the-seq")
    assert _emit_one(str(tmp_path), "U")["seq"] == 1
    assert counter.read_text() == "1"


def test_a_replacement_sink_creates_no_counter_file(tmp_path):
    previous = loop_contract._sink
    loop_contract.set_sink(lambda event: None)
    try:
        _emit_one(str(tmp_path), "S")
        assert list(tmp_path.iterdir()) == []
    finally:
        loop_contract.set_sink(previous)
