"""Durable HITL queue: park/resume, idempotency, restart survival and fail-closed corrupt files."""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.hitl_queue import HitlQueue, ParkedStep


def test_park_resume_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    queue = HitlQueue(path)
    step = queue.park("PH-7.u1", "PH-7", ["HITL-02", "HITL-01"], now=100.0)
    assert step.status == "parked"
    assert step.blocking_ids == ["HITL-01", "HITL-02"]
    assert step.parked_at == 100.0
    assert queue.blocked_count() == 1

    # Re-parking the same step keeps the first parked_at.
    again = queue.park("PH-7.u1", "PH-7", ["HITL-01", "HITL-02"], now=200.0)
    assert again.parked_at == 100.0
    assert again.status == "parked"

    resumed = queue.resume("PH-7.u1", "  answer text  ", now=300.0)
    assert resumed.status == "resumed"
    assert resumed.answer == "answer text"
    assert resumed.resumed_at == 300.0
    assert queue.blocked_count() == 0

    # Survives restart: a fresh instance reads the resumed state from the file.
    reopened = HitlQueue(path)
    loaded = reopened.get("PH-7.u1")
    assert loaded is not None
    assert loaded.status == "resumed"
    assert loaded.answer == "answer text"
    assert reopened.parked()[0].step_id == "PH-7.u1"


def test_resume_is_idempotent_and_validates_inputs(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    queue = HitlQueue(path)
    queue.park("s1", "PH-7", ["HITL-01"], now=1.0)
    first = queue.resume("s1", "done", now=2.0)
    second = queue.resume("s1", "done", now=3.0)
    assert first == second

    with pytest.raises(SwarmError) as excinfo:
        queue.resume("missing", "x")
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        queue.resume("s1", "   ")
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        queue.park("", "PH-7", ["HITL-01"])
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        queue.park("s2", "PH-7", [])
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        queue.park("s3", "PH-7", [""])
    assert excinfo.value.code is ErrorCode.E_INPUT

    # A resumed step re-parked later starts over as parked.
    again = queue.park("s1", "PH-7", ["HITL-01"], now=9.0)
    assert again.status == "parked"
    assert again.answer is None
    assert again.resumed_at is None
    assert again.parked_at == 9.0


def test_corrupt_queue_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        HitlQueue(path)
    assert excinfo.value.code is ErrorCode.E_INTERNAL
    path.write_text('{"version": 1, "steps": "nope"}', encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        HitlQueue(path)
    assert excinfo.value.code is ErrorCode.E_INTERNAL
    path.write_text('{"version": 2, "steps": {}}', encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        HitlQueue(path)
    assert excinfo.value.code is ErrorCode.E_INTERNAL


def test_step_serialisation_rejects_bad_status() -> None:
    with pytest.raises(SwarmError) as excinfo:
        ParkedStep.from_dict(
            {"step_id": "s", "phase": "PH-7", "blocking_ids": ["HITL-01"], "status": "weird", "parked_at": 1.0}
        )
    assert excinfo.value.code is ErrorCode.E_INTERNAL
