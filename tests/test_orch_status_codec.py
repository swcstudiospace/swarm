"""Round-trip and error-parity tests for swarm.orch_status_codec (schema v1, U22).

Fixtures mirror the Rust guest tests in crates/gsd-route/src/orch_status_wire.rs and the
host builder's canonical key order. Error strings are the guest's, byte for byte.
"""

import json

import pytest

from swarm.orch_status_codec import (
    HistoryRequest,
    OrchStatusCodecError,
    OrchStatusRequest,
    ReplyWire,
    VerdictEntry,
    decode_reply_wire,
    decode_request,
    encode_reply_wire,
    encode_request,
)

LIST_REQUEST = {
    "mode": "list",
    "agent": "A01",
    "script": "orch_status",
    "correlation": "C1",
    "db_path": "/x/tasks.db",
    "swarm_dir": "/x",
    "events": 3,
    "tasks": [
        {
            "task_id": "T-A",
            "state": "IN_REVIEW",
            "agent_id": "A05",
            "dag_depth": 1,
            "attempt": 0,
            "rework_loops": 0,
            "risk_class": "low",
            "depends_on": "[]",
            "notes": "{}",
            "outputs": "[]",
        }
    ],
    "verdicts": [
        {
            "task_id": "T-A",
            "rows": [
                {
                    "task_id": "T-A",
                    "gate": "review",
                    "verdict": "pass",
                    "findings": "[]",
                    "envelope_json": None,
                    "ts": 2.0,
                }
            ],
        }
    ],
    "history": None,
    "now_wall": 0.0,
    "event_walls": {},
}

HISTORY_REQUEST = {
    **LIST_REQUEST,
    "mode": "history",
    "correlation": None,
    "events": 0,
    "tasks": [],
    "history": {
        "task_id": "T-A",
        "task": {"task_id": "T-A", "state": "DONE"},
        "transitions": [{"to_state": "CREATED", "from_state": None}],
    },
}


def _wire(payload: dict) -> bytes:
    return json.dumps(payload, indent=2, ensure_ascii=True).encode("utf-8")


@pytest.mark.parametrize("payload", [LIST_REQUEST, HISTORY_REQUEST])
def test_canonical_requests_round_trip_byte_identical(payload):
    raw = _wire(payload)
    assert encode_request(decode_request(raw)) == raw


def test_decode_list_fields():
    request = decode_request(LIST_REQUEST)
    assert request.mode == "list"
    assert request.agent == "A01"
    assert request.correlation == "C1"
    assert request.events == 3
    assert request.tasks[0]["task_id"] == "T-A"
    assert request.verdicts == (
        VerdictEntry(
            task_id="T-A",
            rows=(
                {
                    "task_id": "T-A",
                    "gate": "review",
                    "verdict": "pass",
                    "findings": "[]",
                    "envelope_json": None,
                    "ts": 2.0,
                },
            ),
        ),
    )
    assert request.history is None
    assert request.now_wall == 0.0
    assert request.event_walls == ()


def test_decode_history_fields():
    request = decode_request(_wire(HISTORY_REQUEST))
    assert request.mode == "history"
    assert request.tasks == ()
    assert request.history == HistoryRequest(
        task_id="T-A",
        task={"task_id": "T-A", "state": "DONE"},
        transitions=({"to_state": "CREATED", "from_state": None},),
    )


def test_oversize_int_anywhere_is_invalid_json_on_every_path():
    big = 2**63
    for payload in (
        {**LIST_REQUEST, "unknown": big},
        {**LIST_REQUEST, "tasks": [{**LIST_REQUEST["tasks"][0], "n": big}]},
        {**LIST_REQUEST, "verdicts": [{"task_id": "T-A", "rows": [{"ts": big}]}]},
        {**HISTORY_REQUEST, "tasks": [{"n": big}]},
    ):
        for data in (payload, _wire(payload)):
            with pytest.raises(OrchStatusCodecError) as excinfo:
                decode_request(data)
            assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_noncanonical_ignored_field_normalizes_to_host_form():
    listed = decode_request({**LIST_REQUEST, "history": HISTORY_REQUEST["history"]})
    assert listed.history is None
    assert json.loads(encode_request(listed))["history"] is None
    histored = decode_request({**HISTORY_REQUEST, "tasks": LIST_REQUEST["tasks"]})
    assert histored.tasks == ()
    assert json.loads(encode_request(histored))["tasks"] == []
    missing = {k: v for k, v in HISTORY_REQUEST.items() if k != "tasks"}
    assert decode_request(missing).tasks == ()
    decode_request({k: v for k, v in LIST_REQUEST.items() if k != "history"})


def test_encode_rejects_non_finite_now_wall():
    request = decode_request(LIST_REQUEST)
    bad = OrchStatusRequest(**{**request.__dict__, "now_wall": float("inf")})
    with pytest.raises(ValueError):
        encode_request(bad)


def test_schema_requires_mode_field_only_conditionally():
    from pathlib import Path

    schema = json.loads(
        (Path(__file__).parent.parent / "schemas" / "orch_status_invoke.v1.json").read_text()
    )
    request = schema["$defs"]["request"]
    assert "tasks" not in request["required"] and "history" not in request["required"]
    required_by_mode = {
        clause["if"]["properties"]["mode"]["const"]: clause["then"]["required"]
        for clause in request["allOf"]
    }
    assert required_by_mode == {"history": ["history"], "list": ["tasks"]}


def test_absent_optionals_normalize_like_the_guest():
    payload = {k: v for k, v in LIST_REQUEST.items() if k not in ("now_wall", "event_walls")}
    request = decode_request(payload)
    assert request.now_wall == 0.0
    assert request.event_walls == ()


def test_encode_from_dataclass_matches_host_bytes():
    request = OrchStatusRequest(
        mode="list",
        agent="A01",
        script="orch_status",
        correlation="C1",
        db_path="/x/tasks.db",
        swarm_dir="/x",
        events=3,
        tasks=LIST_REQUEST["tasks"],
        verdicts=decode_request(LIST_REQUEST).verdicts,
        history=None,
    )
    assert encode_request(request) == _wire(LIST_REQUEST)


def test_reply_wire_round_trip_byte_identical():
    reply = ReplyWire(exit_code=0, stdout='{"status": "ok"}\n')
    raw = encode_reply_wire(reply)
    assert decode_reply_wire(raw) == reply
    assert encode_reply_wire(decode_reply_wire(raw)) == raw


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({}, "E-INPUT: request field mode is missing or has the wrong type"),
        ({"mode": "list"}, "E-INPUT: request field agent is missing or has the wrong type"),
        (
            {**LIST_REQUEST, "mode": "bogus"},
            'E-INPUT: request field mode must be "list" or "history"',
        ),
        (
            {**LIST_REQUEST, "verdicts": LIST_REQUEST["verdicts"] * 2},
            "E-INPUT: request field verdicts has a duplicate task entry",
        ),
        (
            {**LIST_REQUEST, "events": True},
            "E-INPUT: request field events is missing or has the wrong type",
        ),
        (
            {**LIST_REQUEST, "now_wall": "soon"},
            "E-INPUT: request field now_wall is missing or has the wrong type",
        ),
        (
            {**LIST_REQUEST, "event_walls": {"T-A": ["x"]}},
            "E-INPUT: request field event_walls is missing or has the wrong type",
        ),
        (
            {**LIST_REQUEST, "verdicts": [{"task_id": "T-A", "rows": [1]}]},
            "E-INPUT: request field verdicts rows is missing or has the wrong type",
        ),
        (
            {**HISTORY_REQUEST, "history": {**HISTORY_REQUEST["history"], "task": "T-A"}},
            "E-INPUT: request field history.task is missing or has the wrong type",
        ),
    ],
)
def test_request_errors_match_guest_messages(payload, message):
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(payload)
    assert str(excinfo.value) == message
    assert excinfo.value.code == "E-INPUT"


def test_utf8_and_json_faults():
    with pytest.raises(OrchStatusCodecError) as utf8:
        decode_request(b"{\xff\xfe")
    assert str(utf8.value) == "E-INPUT: request is not valid UTF-8"
    with pytest.raises(OrchStatusCodecError) as bad_json:
        decode_request(b"{")
    assert str(bad_json.value) == "E-INPUT: invalid JSON"
    with pytest.raises(OrchStatusCodecError) as out_of_range:
        decode_request(b'{"mode": "list", "events": 99999999999999999999}')
    assert str(out_of_range.value) == "E-INPUT: invalid JSON"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"\xff", "E-CONTRACT: reply is not valid UTF-8"),
        (b"{", "E-CONTRACT: reply is not valid JSON"),
        (b"[1, 2]", "E-CONTRACT: reply must be a JSON object"),
        (b'{"exit_code": 0}', "E-CONTRACT: reply must hold exactly exit_code and stdout"),
        (
            b'{"exit_code": 0, "stdout": "x", "extra": 1}',
            "E-CONTRACT: reply must hold exactly exit_code and stdout",
        ),
        (
            b'{"exit_code": "0", "stdout": "x"}',
            "E-CONTRACT: reply exit_code must be an integer",
        ),
        (
            b'{"exit_code": 2147483648, "stdout": "x"}',
            "E-CONTRACT: reply exit_code is out of range",
        ),
        (
            b'{"exit_code": 0, "stdout": 1}',
            "E-CONTRACT: reply stdout must be a string",
        ),
    ],
)
def test_reply_errors_match_guest_messages(raw, message):
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_reply_wire(raw)
    assert str(excinfo.value) == message
    assert excinfo.value.code == "E-CONTRACT"
