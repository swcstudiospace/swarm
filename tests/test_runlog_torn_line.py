"""P2-11: one torn trailing line (a crash mid-append) must not make read_events raise for every caller."""


def test_read_events_skips_a_torn_trailing_line(swarm_dir):
    from swarm.runlog import emit, read_events
    emit("swarm.one", {"n": 1}, source="t", correlation_id="c", tee=False)
    emit("swarm.two", {"n": 2}, source="t", correlation_id="c", tee=False)
    with (swarm_dir / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"type":')  # no closing brace, no newline: what a crash during append leaves behind
    events = read_events()
    assert [e["type"] for e in events] == ["swarm.one", "swarm.two"]
    assert [e["type"] for e in read_events(event_type="swarm.two")] == ["swarm.two"]


def _all_records(swarm_dir):
    import gzip
    import json
    records = []
    for gz in sorted(swarm_dir.glob("events-*.jsonl.gz")):
        with gzip.open(gz, "rt", encoding="utf-8") as f:
            records.extend(json.loads(line) for line in f if line.strip())
    fresh = swarm_dir / "events.jsonl"
    if fresh.exists():
        records.extend(json.loads(line) for line in fresh.read_text(encoding="utf-8").splitlines() if line.strip())
    return records


def test_rotation_above_tiny_threshold_is_lossless(swarm_dir, monkeypatch):
    from swarm.runlog import emit, read_events
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "10")
    emitted = [emit("swarm.one", {"n": n}, source="t", correlation_id="c", tee=False) for n in (1, 2, 3)]
    assert [e["payload"]["n"] for e in emitted] == [1, 2, 3]  # emit return shape unchanged by rotation
    assert set(emitted[0]) == {"ts", "type", "source", "correlation_id", "task_id", "payload", "msg_id"}
    rotated = sorted(swarm_dir.glob("events-*.jsonl.gz"))
    assert rotated, "expected at least one rotated gzip archive"
    assert all(name.startswith("events-") and name.endswith(".jsonl.gz") for name in (p.name for p in rotated))
    assert [e["payload"]["n"] for e in _all_records(swarm_dir)] == [1, 2, 3]
    # Torn-line tolerance still holds on the fresh file after rotation.
    with (swarm_dir / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"type":')
    assert read_events()


def test_no_rotation_below_threshold(swarm_dir, monkeypatch):
    from swarm.runlog import emit, read_events
    monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", "1000000")
    emit("swarm.one", {"n": 1}, source="t", correlation_id="c", tee=False)
    emit("swarm.two", {"n": 2}, source="t", correlation_id="c", tee=False)
    assert not list(swarm_dir.glob("events-*.jsonl.gz"))
    assert [e["type"] for e in read_events()] == ["swarm.one", "swarm.two"]


def test_invalid_max_bytes_falls_back_to_default(swarm_dir, monkeypatch):
    from swarm.runlog import emit, read_events
    for bad in ("0", "-5", "not-a-number"):
        monkeypatch.setenv("SWARM_EVENTS_MAX_BYTES", bad)
        emit("swarm.one", {"n": 1}, source="t", correlation_id="c", tee=False)
    assert not list(swarm_dir.glob("events-*.jsonl.gz"))
    assert len(read_events()) == 3
