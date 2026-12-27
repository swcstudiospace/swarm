"""U37: write-time event schema checks, size/age rotation, retention caps and rotating readers."""
from __future__ import annotations

import gzip
import json
import os
import threading
import time
from pathlib import Path

import pytest


def _imports():
    from swarm import runlog
    from swarm.errors import ErrorCode, SwarmError
    return runlog, ErrorCode, SwarmError


def test_schema_known_event_rejects_missing_required_fields(swarm_dir: Path) -> None:
    runlog, ErrorCode, SwarmError = _imports()
    with pytest.raises(SwarmError) as excinfo:
        runlog.emit("swarm.run.started", {"run_id": "r1"}, source="t", correlation_id="c", tee=False)
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert "invalid event" in str(excinfo.value)
    assert not (swarm_dir / "events.jsonl").exists()


def test_schema_known_event_accepts_valid_payload(swarm_dir: Path) -> None:
    runlog = _imports()[0]
    payload = {
        "run_id": "r1",
        "agent": "A01",
        "attempt": 1,
        "sid": "s",
        "runtime": "claude",
        "started_wall": 1.0,
        "deadline_wall": 2.0,
        "budget_max_wall_s": 60,
    }
    record = runlog.emit("swarm.run.started", payload, source="t", correlation_id="c", tee=False)
    assert record["type"] == "swarm.run.started"
    assert [r["type"] for r in runlog.read_events()] == ["swarm.run.started"]


def test_unknown_event_type_accepts_baseline_shape_but_rejects_malformed(swarm_dir: Path) -> None:
    runlog, ErrorCode, SwarmError = _imports()
    runlog.emit("phase.init", {"phase": "init"}, source="t", correlation_id="c", tee=False)
    assert runlog.digest_events(swarm_dir)["records"] == 1
    with pytest.raises(SwarmError) as excinfo:
        runlog.emit("phase.init", [], source="t", tee=False)  # type: ignore[arg-type]
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        runlog.emit("phase.init", {"phase": "init"}, source="", tee=False)
    assert excinfo.value.code is ErrorCode.E_INPUT


def test_rotation_by_age_is_lossless_and_readers_follow_archives(swarm_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", str(10**9))
    monkeypatch.setenv("SWARM_EVENTS_ROTATE_AGE_S", "1")
    runlog.emit("engine.one", {"n": 1}, source="t", correlation_id="c", tee=False)
    old = time.time() - 100
    os.utime(swarm_dir / "events.jsonl", (old, old))
    runlog.emit("engine.two", {"n": 2}, source="t", correlation_id="c", tee=False)
    archives = sorted(swarm_dir.glob("events-*.jsonl.gz"))
    assert archives
    events = runlog.read_events()
    assert [e["payload"]["n"] for e in events] == [1, 2]
    digest = runlog.digest_events(swarm_dir)
    assert digest["records"] == 2
    assert digest["engine"] == {"one": 1, "two": 1}


def test_a_record_emitted_during_rotation_is_not_lost(swarm_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SwarmAuditCore-4: an append that lands between the gzip copy and the unlink must not be deleted with the file."""
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "1")
    runlog.emit("engine.seed", {"n": 0}, source="t", correlation_id="c", tee=False)
    copy = runlog.shutil.copyfileobj
    peer = threading.Thread(target=runlog.emit, args=("engine.n", {"n": 2}),
                            kwargs={"source": "t", "correlation_id": "c", "tee": False})

    def copy_then_let_a_peer_emit(src, dst) -> None:
        copy(src, dst)
        monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", str(10**9))  # the peer only appends
        peer.start()
        peer.join(timeout=0.5)  # with the lock it is still waiting here; without it, it has appended

    monkeypatch.setattr(runlog.shutil, "copyfileobj", copy_then_let_a_peer_emit)
    runlog.emit("engine.n", {"n": 1}, source="t", correlation_id="c", tee=False)
    peer.join()
    assert sorted(e["payload"]["n"] for e in runlog.read_events()) == [0, 1, 2]


def test_archive_retention_cap_keeps_newest_and_readers_do_not_error(
    swarm_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "10")
    monkeypatch.setenv("SWARM_EVENTS_MAX_ARCHIVES", "2")
    monkeypatch.setenv("SWARM_EVENTS_RETENTION_DAYS", "30")
    for n in (1, 2, 3, 4):
        runlog.emit("engine.one", {"n": n}, source="t", correlation_id="c", tee=False)
    archives = sorted(swarm_dir.glob("events-*.jsonl.gz"))
    assert len(archives) == 2
    payloads = [e["payload"]["n"] for e in runlog.read_events()]
    assert payloads == [2, 3, 4]
    assert runlog.digest_events(swarm_dir)["records"] == 3


def test_retention_age_drops_old_archive_and_missing_archive_is_tolerated(
    swarm_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "10")
    monkeypatch.setenv("SWARM_EVENTS_MAX_ARCHIVES", "20")
    monkeypatch.setenv("SWARM_EVENTS_RETENTION_DAYS", "1")
    for n in (1, 2, 3):
        runlog.emit("engine.one", {"n": n}, source="t", correlation_id="c", tee=False)
    archives = sorted(swarm_dir.glob("events-*.jsonl.gz"))
    assert archives
    old = time.time() - 10 * 86400
    os.utime(archives[0], (old, old))
    runlog.emit("engine.one", {"n": 4}, source="t", correlation_id="c", tee=False)
    remaining = sorted(swarm_dir.glob("events-*.jsonl.gz"))
    assert archives[0] not in remaining
    # Removing an archive between readers must not raise and must preserve what remains.
    remaining[0].unlink(missing_ok=True)
    assert [e["payload"]["n"] for e in runlog.read_events()] == [3, 4]


def test_rotated_gzip_contains_complete_json_lines(swarm_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "10")
    runlog.emit("engine.one", {"n": 1}, source="t", correlation_id="c", tee=False)
    runlog.emit("engine.one", {"n": 2}, source="t", correlation_id="c", tee=False)
    archive = sorted(swarm_dir.glob("events-*.jsonl.gz"))[0]
    with gzip.open(archive, "rt", encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    assert lines[0]["payload"]["n"] == 1


def test_torn_and_non_object_lines_are_skipped_across_archives_and_fresh(
    swarm_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "10")
    monkeypatch.setenv("SWARM_EVENTS_MAX_ARCHIVES", "20")
    monkeypatch.setenv("SWARM_EVENTS_RETENTION_DAYS", "30")
    runlog.emit("engine.one", {"n": 1}, source="t", correlation_id="c", tee=False)
    fresh = swarm_dir / "events.jsonl"
    with fresh.open("a", encoding="utf-8") as handle:
        handle.write('{"type":')  # torn tail rotated into the first archive
    runlog.emit("engine.two", {"n": 2}, source="t", correlation_id="c", tee=False)
    assert sorted(swarm_dir.glob("events-*.jsonl.gz"))
    with fresh.open("a", encoding="utf-8") as handle:
        handle.write('"not-an-object"\nnull\n{"type":')
    events = runlog.read_events()
    assert [e["payload"]["n"] for e in events] == [1, 2]
    assert runlog.digest_events(swarm_dir)["records"] == 2


def test_digest_follows_rotated_stream_without_duplicates(swarm_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runlog = _imports()[0]
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "10")
    monkeypatch.setenv("SWARM_EVENTS_MAX_ARCHIVES", "20")
    monkeypatch.setenv("SWARM_EVENTS_RETENTION_DAYS", "30")
    for n in (1, 2, 3, 4):
        runlog.emit("engine.one", {"n": n}, source="t", correlation_id="c", tee=False)
    archives = sorted(swarm_dir.glob("events-*.jsonl.gz"))
    assert len(archives) == 3
    digest_dir = runlog.digest_events(swarm_dir)
    assert digest_dir == runlog.digest_events(swarm_dir / "events.jsonl")
    assert digest_dir["records"] == 4
    assert runlog.digest_events(archives[0])["records"] == 1
    assert [e["payload"]["n"] for e in runlog.read_events(correlation_id="c")] == [1, 2, 3, 4]
