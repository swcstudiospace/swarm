"""Phase 6 correlation consumer core: swarm.correlation + runlog payload node_id."""

import json

CORR = "550e8400-e29b-41d4-a716-446655440000"
RECORD_KEYS = {"ts", "type", "source", "correlation_id", "task_id", "payload", "msg_id"}


def _records(swarm_dir):
    path = swarm_dir / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- validate_id boundaries -------------------------------------------------

def test_validate_id_accepts_uuid_graph_node_and_max_length():
    from swarm.correlation import validate_id

    assert validate_id(CORR, "correlation_id") == CORR
    assert validate_id("n3", "node_id") == "n3"
    assert validate_id("a" * 128, "correlation_id") == "a" * 128
    assert validate_id("A.b_c-d9", "node_id") == "A.b_c-d9"


def test_validate_id_rejects_empty_spaces_slash_and_overlong():
    from swarm.correlation import validate_id

    for bad in ("", None, " ", "has space", " n3", "n3 ", "a/b", "/n3", "n/3", "a" * 129, ".n3", "-n3", "_n3"):
        assert validate_id(bad, "node_id") is None, bad
    assert validate_id(123, "node_id") is None  # never raises on non-strings


# --- context_for_task ---------------------------------------------------------

def test_context_for_task_notes_dict():
    from swarm.correlation import context_for_task

    ctx = context_for_task({"correlation_id": CORR, "notes_json": {"node_id": "n3"}})
    assert ctx.correlation_id == CORR
    assert ctx.node_id == "n3"
    assert ctx.id_less is False
    # Frozen surface shape: {correlation_id, node_id, id_less}
    assert ctx["correlation_id"] == CORR and ctx["node_id"] == "n3" and ctx["id_less"] is False
    assert dict(ctx) == {"correlation_id": CORR, "node_id": "n3", "id_less": False}


def test_context_for_task_notes_json_string_and_graph_node_id_fallback():
    from swarm.correlation import context_for_task

    ctx = context_for_task({"correlation_id": CORR, "notes": json.dumps({"graph_node_id": "n7"})})
    assert (ctx.correlation_id, ctx.node_id, ctx.id_less) == (CORR, "n7", False)

    ctx = context_for_task({"correlation_id": CORR, "notes_json": json.dumps({"node_id": "n4", "graph_node_id": "n9"})})
    assert ctx.node_id == "n4"  # node_id preferred over graph_node_id

    ctx = context_for_task({"correlation_id": CORR, "notes": {"graph_node_id": "n8"}})
    assert ctx.node_id == "n8"


def test_context_for_task_missing_and_invalid_are_id_less_and_never_raise():
    from swarm.correlation import context_for_task

    for row in ({}, {"correlation_id": None}, {"notes": "{not json"}, {"notes_json": "[]"}, None):
        ctx = context_for_task(row)
        assert ctx.correlation_id is None and ctx.node_id is None and ctx.id_less is True

    ctx = context_for_task({"correlation_id": "bad id/with slash", "notes_json": {"node_id": "bad node"}})
    assert ctx.correlation_id is None and ctx.node_id is None and ctx.id_less is True


# --- context_from_env ---------------------------------------------------------

def test_context_from_env(monkeypatch):
    from swarm.correlation import context_from_env

    ctx = context_from_env({"SWARM_CORRELATION_ID": CORR, "SWARM_NODE_ID": "n3"})
    assert (ctx.correlation_id, ctx.node_id, ctx.id_less) == (CORR, "n3", False)

    assert context_from_env({}).id_less is True
    assert context_from_env({"SWARM_CORRELATION_ID": "bad/id", "SWARM_NODE_ID": "bad id"}).node_id is None

    monkeypatch.setenv("SWARM_CORRELATION_ID", CORR)
    monkeypatch.setenv("SWARM_NODE_ID", "n5")
    ctx = context_from_env()
    assert (ctx.correlation_id, ctx.node_id) == (CORR, "n5")


# --- runlog.emit --------------------------------------------------------------

def test_emit_writes_payload_node_id_and_correlation_id(swarm_dir):
    from swarm.runlog import emit

    record = emit("agent.log", {"msg": "hi"}, source="agent", correlation_id=CORR, task_id="T-1", node_id="n3", tee=False)
    assert set(record) == RECORD_KEYS  # no new top-level record key
    assert "node_id" not in record
    assert record["correlation_id"] == CORR
    assert record["payload"]["node_id"] == "n3"

    stored = _records(swarm_dir)
    assert len(stored) == 1
    assert set(stored[0]) == RECORD_KEYS
    assert stored[0]["correlation_id"] == CORR
    assert stored[0]["payload"]["node_id"] == "n3"


def test_emit_id_less_has_no_node_id_key(swarm_dir):
    from swarm.runlog import emit

    emit("agent.log", {"msg": "hi"}, source="agent", tee=False)
    emit("agent.log", {"msg": "hi"}, source="agent", correlation_id=CORR, node_id="bad node/id", tee=False)
    stored = _records(swarm_dir)
    assert len(stored) == 2
    assert all("node_id" not in r["payload"] for r in stored)
    assert all(set(r) == RECORD_KEYS for r in stored)
    assert stored[0]["correlation_id"] is None


def test_emit_does_not_mutate_caller_payload(swarm_dir):
    from swarm.runlog import emit

    payload = {"msg": "hi"}
    emit("agent.log", payload, source="agent", correlation_id=CORR, node_id="n3", tee=False)
    assert payload == {"msg": "hi"}


# --- fixture flow: offer-to-verdict hop at log level --------------------------

def test_fixture_flow_task_context_carries_through_both_record_styles(swarm_dir):
    from swarm.correlation import context_for_task
    from swarm.runlog import emit, read_events

    row = {"task_id": "T-1", "correlation_id": CORR, "notes_json": {"node_id": "n3"}}
    ctx = context_for_task(row)
    assert ctx.id_less is False

    emit("agent.log", {"msg": "offer"}, source="agent", correlation_id=ctx.correlation_id,
         task_id=row["task_id"], node_id=ctx.node_id, tee=False)
    emit("swarm.run.activity", {"event": "verdict", "run_id": "T-1.a1", "agent": "a05-backend", "tool": "bash", "text": "verdict", "tool_calls": 1, "turns": 1, "tokens": 0}, source="swarm_run", correlation_id=ctx.correlation_id,
         task_id=row["task_id"], node_id=ctx.node_id, tee=False)

    stored = _records(swarm_dir)
    assert [r["type"] for r in stored] == ["agent.log", "swarm.run.activity"]
    for record in stored:
        assert set(record) == RECORD_KEYS
        assert record["correlation_id"] == CORR
        assert record["payload"]["node_id"] == "n3"

    # The same hop is visible through the filtered reader.
    assert len(read_events(correlation_id=CORR)) == 2
