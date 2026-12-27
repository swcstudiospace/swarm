"""U11: the Python emitter contract the Phoenix channel reader depends on.

`swarm.loop_contract.emit_transition` (default sink) is the single emission
path for `loop.transition` events: one runlog record per emit in
``events.jsonl`` with a per-ledger monotonic ``payload.seq``. The Elixir
`LoopTransitionChannel` tails that same file and cursors on ``seq`` — this
suite pins the shape it consumes (no second writer is added by U11).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm import loop_contract
from swarm.runlog import read_events


@pytest.fixture(autouse=True)
def _default_sink():
    loop_contract.set_sink(None)
    yield
    loop_contract.set_sink(None)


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
