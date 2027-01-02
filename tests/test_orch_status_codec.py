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
    # Unknown top-level keys are ignored entirely, oversize ints included.
    assert decode_request({**LIST_REQUEST, "unknown": big}).mode == "list"
    for payload in (
        {**LIST_REQUEST, "tasks": [{**LIST_REQUEST["tasks"][0], "n": big}]},
        {**LIST_REQUEST, "verdicts": [{"task_id": "T-A", "rows": [{"ts": big}]}]},
        {**HISTORY_REQUEST, "tasks": [{"n": big}]},
    ):
        for data in (payload, _wire(payload)):
            with pytest.raises(OrchStatusCodecError) as excinfo:
                decode_request(data)
            assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_opposite_mode_field_with_data_is_rejected():
    with pytest.raises(OrchStatusCodecError) as listed:
        decode_request({**LIST_REQUEST, "history": HISTORY_REQUEST["history"]})
    assert str(listed.value) == "E-INPUT: request field history is missing or has the wrong type"
    with pytest.raises(OrchStatusCodecError) as histored:
        decode_request({**HISTORY_REQUEST, "tasks": LIST_REQUEST["tasks"]})
    assert str(histored.value) == "E-INPUT: request field tasks is missing or has the wrong type"
    missing = {k: v for k, v in HISTORY_REQUEST.items() if k != "tasks"}
    assert decode_request(missing).tasks == ()
    decode_request({k: v for k, v in LIST_REQUEST.items() if k != "history"})


def test_nonfinite_and_overflow_are_invalid_json_on_every_path():
    inf = float("inf")
    for payload in (
        {**LIST_REQUEST, "now_wall": inf},
        {**LIST_REQUEST, "now_wall": -inf},
        {**LIST_REQUEST, "event_walls": {"T-A": [inf]}},
        {**LIST_REQUEST, "tasks": [{**LIST_REQUEST["tasks"][0], "n": inf}]},
        {**LIST_REQUEST, "verdicts": [{"task_id": "T-A", "rows": [{"ts": inf}]}]},
        {**HISTORY_REQUEST, "history": {**HISTORY_REQUEST["history"], "task": {"n": inf}}},
    ):
        with pytest.raises(OrchStatusCodecError) as excinfo:
            decode_request(payload)
        assert str(excinfo.value) == "E-INPUT: invalid JSON"
    for raw in (
        _wire(LIST_REQUEST).replace(b'"now_wall": 0.0', b'"now_wall": 1e999'),
        _wire(LIST_REQUEST).replace(b'"now_wall": 0.0', b'"now_wall": -1e999'),
        json.dumps({**LIST_REQUEST, "event_walls": {"T-A": [1]}}, separators=(",", ":")).encode().replace(b"[1]", b"[1e999]"),
    ):
        assert b"1e999" in raw
        with pytest.raises(OrchStatusCodecError) as excinfo:
            decode_request(raw)
        assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_encode_rejects_cyclic_rows():
    base = decode_request(LIST_REQUEST)
    history_base = decode_request(HISTORY_REQUEST)
    cyclic: dict = {"task_id": "T-A"}
    cyclic["self"] = cyclic
    cyclic_list: dict = {"n": []}
    cyclic_list["n"].append(cyclic_list["n"])
    cases = [
        OrchStatusRequest(**{**base.__dict__, "tasks": (cyclic,)}),
        OrchStatusRequest(**{**base.__dict__, "tasks": (cyclic_list,)}),
        OrchStatusRequest(
            **{**base.__dict__, "verdicts": (VerdictEntry(task_id="T-A", rows=(cyclic,)),)}
        ),
        OrchStatusRequest(
            **{
                **history_base.__dict__,
                "history": HistoryRequest(task_id="T-A", task=cyclic, transitions=()),
            }
        ),
        OrchStatusRequest(
            **{
                **history_base.__dict__,
                "history": HistoryRequest(task_id="T-A", task=None, transitions=(cyclic,)),
            }
        ),
    ]
    for bad in cases:
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_shared_dag_and_hostile_mapping_are_bounded():
    from collections.abc import Mapping as _Mapping

    # Per-node (not per-path) pruning: this DAG would expand exponentially
    # per-path; decode validates without expanding it.
    dag: object = [1]
    for _ in range(60):
        dag = [dag, dag]
    request = decode_request({**LIST_REQUEST, "unknown": dag})
    assert request.mode == "list"

    class Hostile(_Mapping):
        def __getitem__(self, key):
            raise RuntimeError("boom")

        def __iter__(self):
            raise RuntimeError("boom")

        def __len__(self):
            return 0

    base = decode_request(LIST_REQUEST)
    for bad in (
        OrchStatusRequest(**{**base.__dict__, "tasks": (Hostile(),)}),
    ):
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == "E-INPUT: invalid JSON"
    # A hostile unknown top-level value is never even read.
    assert decode_request({**LIST_REQUEST, "unknown": Hostile()}).mode == "list"


def test_huge_int_literal_in_unknown_field_is_ignored_but_known_field_rejected():
    big = b"9" * 5000
    raw = _wire({**LIST_REQUEST, "unknown": 1}).replace(b'"unknown": 1', b'"unknown": ' + big)
    assert decode_request(raw).mode == "list"
    nested = _wire({**LIST_REQUEST, "unknown": {"deep": [1]}}).replace(b"[1]", b"[" + big + b"]")
    assert decode_request(nested).mode == "list"
    known = _wire(LIST_REQUEST).replace(b'"events": 3', b'"events": ' + big)
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(known)
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    with pytest.raises(OrchStatusCodecError) as reply_exc:
        decode_reply_wire(b'{"exit_code": ' + big + b', "stdout": "x"}')
    assert str(reply_exc.value) == "E-CONTRACT: reply is not valid JSON"


def test_encode_rejects_exponentially_shared_dag_but_allows_small_sharing():
    base = decode_request(LIST_REQUEST)
    dag: object = [1]
    for _ in range(60):
        dag = [dag, dag]
    bad = OrchStatusRequest(**{**base.__dict__, "tasks": ({"n": dag},)})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    shared = [1, 2]
    ok = OrchStatusRequest(**{**base.__dict__, "tasks": ({"a": shared, "b": shared},)})
    assert decode_request(encode_request(ok)).tasks[0] == {"a": [1, 2], "b": [1, 2]}


def test_encode_rejects_string_amplification_dag():
    # Byte amplification, not node count: ~262k leaves under the node
    # bound, but each leaf is one shared long string (value and key forms).
    base = decode_request(LIST_REQUEST)
    big = "x" * 100_000
    for leaf in ([big], [{big: 1}]):
        dag: object = leaf
        for _ in range(18):
            dag = [dag, dag]
        bad = OrchStatusRequest(**{**base.__dict__, "tasks": ({"n": dag},)})
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_nested_mapping_proxy_fault_precedes_duplicate_verdict_on_both_paths():
    from types import MappingProxyType

    proxy = MappingProxyType({"a": 1})
    payload = {
        **LIST_REQUEST,
        "verdicts": [
            {"task_id": "T-A", "rows": [{"n": proxy}]},
            {"task_id": "T-A", "rows": []},
        ],
    }
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(payload)
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    base = decode_request(LIST_REQUEST)
    bad = OrchStatusRequest(
        **{
            **base.__dict__,
            "verdicts": (
                VerdictEntry(task_id="T-A", rows=({"n": proxy},)),
                VerdictEntry(task_id="T-A", rows=()),
            ),
        }
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_decode_rejects_non_json_row_values():
    import datetime
    from decimal import Decimal
    from types import MappingProxyType

    for value in ({1, 2}, b"bytes", Decimal("1.5"), datetime.datetime(2020, 1, 1), object(), MappingProxyType({"a": 1})):
        for payload in (
            {**LIST_REQUEST, "tasks": [{"n": value}]},
            {**LIST_REQUEST, "verdicts": [{"task_id": "T-A", "rows": [{"ts": value}]}]},
            {**HISTORY_REQUEST, "history": {**HISTORY_REQUEST["history"], "task": {"n": value}}},
            {
                **HISTORY_REQUEST,
                "history": {**HISTORY_REQUEST["history"], "transitions": [{"n": value}]},
            },
        ):
            with pytest.raises(OrchStatusCodecError) as excinfo:
                decode_request(payload)
            assert str(excinfo.value) == "E-INPUT: invalid JSON"
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_reply_wire(b'{"exit_code": 1e999, "stdout": "x"}')
    assert str(excinfo.value) == "E-CONTRACT: reply is not valid JSON"


def test_encode_rejects_non_json_row_values():
    from types import MappingProxyType

    base = decode_request(LIST_REQUEST)
    for value in ({1, 2}, b"bytes", object(), MappingProxyType({"a": 1})):
        bad = OrchStatusRequest(**{**base.__dict__, "tasks": ({"n": value},)})
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_encode_rejects_duplicate_event_wall_lanes():
    base = decode_request(LIST_REQUEST)
    bad = OrchStatusRequest(
        **{**base.__dict__, "event_walls": (("T-A", (1.0,)), ("T-A", (2.0,)))}
    )
    with pytest.raises(ValueError):
        encode_request(bad)


def test_encode_rejects_duplicate_verdict_task_ids():
    base = decode_request(LIST_REQUEST)
    bad = OrchStatusRequest(**{**base.__dict__, "verdicts": base.verdicts * 2})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: request field verdicts has a duplicate task entry"


def test_encode_rejects_mode_opposite_field_combos():
    list_base = decode_request(LIST_REQUEST)
    history_base = decode_request(HISTORY_REQUEST)
    cases = (
        (
            OrchStatusRequest(
                **{
                    **list_base.__dict__,
                    "history": HistoryRequest(task_id="T-A", task=None, transitions=()),
                }
            ),
            "E-INPUT: request field history is missing or has the wrong type",
        ),
        (
            OrchStatusRequest(**{**history_base.__dict__, "tasks": tuple(LIST_REQUEST["tasks"])}),
            "E-INPUT: request field tasks is missing or has the wrong type",
        ),
        (
            OrchStatusRequest(**{**history_base.__dict__, "history": None}),
            "E-INPUT: request field history is missing or has the wrong type",
        ),
    )
    for bad, message in cases:
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == message


def test_encode_rejects_unknown_mode():
    base = decode_request(LIST_REQUEST)
    bad = OrchStatusRequest(**{**base.__dict__, "mode": "bogus"})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == 'E-INPUT: request field mode must be "list" or "history"'


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (ReplyWire(exit_code=2**31, stdout="x"), "E-CONTRACT: reply exit_code is out of range"),
        (ReplyWire(exit_code=True, stdout="x"), "E-CONTRACT: reply exit_code must be an integer"),
        (ReplyWire(exit_code=0, stdout=1), "E-CONTRACT: reply stdout must be a string"),
    ],
)
def test_encode_reply_wire_rejects_invalid_fields(reply, message):
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_reply_wire(reply)
    assert str(excinfo.value) == message
    assert excinfo.value.code == "E-CONTRACT"


def test_schema_rejects_nonempty_opposite_mode_field():
    from pathlib import Path

    schema = json.loads(
        (Path(__file__).parent.parent / "schemas" / "orch_status_invoke.v1.json").read_text()
    )
    clauses = {
        c["if"]["properties"]["mode"]["const"]: c["then"]["properties"]
        for c in schema["$defs"]["request"]["allOf"]
    }
    assert clauses["list"]["history"] == {"type": "null"}
    assert clauses["history"]["tasks"] == {"type": "array", "maxItems": 0}
    assert "ignored in list mode" not in schema["$defs"]["historyRequest"]["description"]
    assert "ignored entirely" not in schema["$defs"]["request"]["properties"]["tasks"]["description"]


def test_schema_qualifies_unknown_keys_for_wire_checks():
    from pathlib import Path

    schema = json.loads(
        (Path(__file__).parent.parent / "schemas" / "orch_status_invoke.v1.json").read_text()
    )
    # Unknown keys are ignored entirely, wire checks included.
    assert "unknown keys ignored entirely" in schema["description"]
    request = schema["$defs"]["request"]["description"]
    assert "unknown keys are ignored entirely" in request
    assert "for field validation only" not in request
    assert "Whole-value wire checks run first" in request
    assert "1e999" in request and "'invalid JSON'" in request
    assert "cannot express those wire checks" in schema["description"]
    assert "cannot express those wire checks" in request
    assert "not a substitute for the codecs" in schema["description"]


def test_encode_rejects_invalid_scalar_field_types():
    list_base = decode_request(LIST_REQUEST)
    history_base = decode_request(HISTORY_REQUEST)
    cases = [
        ({"agent": 123}, "agent"),
        ({"script": 1.5}, "script"),
        ({"correlation": 123}, "correlation"),
        ({"db_path": 123}, "db_path"),
        ({"swarm_dir": True}, "swarm_dir"),
        ({"events": True}, "events"),
        ({"events": 1.5}, "events"),
        ({"events": "3"}, "events"),
        ({"verdicts": (VerdictEntry(task_id=123, rows=()),)}, "task_id"),
    ]
    for change, name in cases:
        bad = OrchStatusRequest(**{**list_base.__dict__, **change})
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == f"E-INPUT: request field {name} is missing or has the wrong type"
    bad_history = OrchStatusRequest(
        **{
            **history_base.__dict__,
            "history": HistoryRequest(task_id=123, task=None, transitions=()),
        }
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad_history)
    assert str(excinfo.value) == "E-INPUT: request field history.task_id is missing or has the wrong type"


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
    for clause in request["allOf"]:
        assert clause["if"]["required"] == ["mode"]
    assert schema["$ref"] == "#/$defs/request"
    assert "anyOf" not in schema


def test_absent_optionals_normalize_like_the_guest():
    payload = {k: v for k, v in LIST_REQUEST.items() if k not in ("now_wall", "event_walls")}
    request = decode_request(payload)
    assert request.now_wall == 0.0
    assert request.event_walls == ()


def test_integral_walls_round_trip_byte_identical():
    payload = {**LIST_REQUEST, "now_wall": 5, "event_walls": {"T-A": [7, 2.5]}}
    raw = _wire(payload)
    request = decode_request(raw)
    assert type(request.now_wall) is int
    assert request.event_walls == (("T-A", (7, 2.5)),)
    assert type(request.event_walls[0][1][0]) is int
    assert encode_request(request) == raw
    assert type(decode_request(payload).now_wall) is int


@pytest.mark.parametrize(
    ("history", "message"),
    [
        (
            {"task": None, "transitions": []},
            "E-INPUT: request field history.task_id is missing or has the wrong type",
        ),
        (
            {"task_id": "T-A", "task": None, "transitions": "x"},
            "E-INPUT: request field history.transitions is missing or has the wrong type",
        ),
    ],
)
def test_history_field_names_match_guest(history, message):
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request({**HISTORY_REQUEST, "history": history})
    assert str(excinfo.value) == message


def test_bytes_unknown_duplicates_ignored_but_depth_and_known_duplicates_reject():
    raw = _wire(LIST_REQUEST)
    injected = raw[:-2] + b', "extra": {"k": 1, "k": 2}, "extra": 99999999999999999999999}'
    # Duplicate keys and oversize ints in unknown fields (top-level and
    # nested) are ignored entirely, as the Rust guest ignores them.
    assert decode_request(injected).mode == "list"
    assert decode_request(injected.decode()).mode == "list"
    # Excess depth in an unknown field still rejects on the bytes path.
    deep = ("[" * 200 + "1" + "]" * 200).encode()
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(raw[:-2] + b', "extra": ' + deep + b"}")
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    # A duplicate known top-level key still rejects.
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(raw[:-2] + b', "mode": "list"}')
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    # Duplicates nested inside a known field still reject.
    tasks = b'"tasks": [{"task_id": "T-A", "task_id": "T-B"}]'
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(raw.replace(b'"tasks": [\n    {\n      "task_id": "T-A",', tasks.rstrip(b"]") + b","))
    assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_deep_mapping_is_bounded_and_identity_preserved():
    deep: object = 1
    for _ in range(300):
        deep = [deep]
    # Unknown-field depth is ignored entirely.
    decode_request({**LIST_REQUEST, "unknown": deep})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request({**LIST_REQUEST, "tasks": [{"nested": deep}]})
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    row = {"task_id": "T-A", "nested": {"y": 1}}
    request = decode_request({**LIST_REQUEST, "tasks": [row]})
    assert request.tasks[0] is row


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


def test_duplicate_keys_are_invalid_json():
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request(b'{"mode": "list", "mode": "history"}')
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    with pytest.raises(OrchStatusCodecError) as nested:
        decode_request(b'{"tasks": [{"task_id": "T", "task_id": "U"}]}')
    assert str(nested.value) == "E-INPUT: invalid JSON"
    with pytest.raises(OrchStatusCodecError) as replied:
        decode_reply_wire(b'{"exit_code": 0, "exit_code": 1, "stdout": "x"}')
    assert str(replied.value) == "E-CONTRACT: reply is not valid JSON"


def test_missing_correlation_and_history_task_are_bad_fields():
    with pytest.raises(OrchStatusCodecError) as corr:
        decode_request({k: v for k, v in LIST_REQUEST.items() if k != "correlation"})
    assert str(corr.value) == "E-INPUT: request field correlation is missing or has the wrong type"
    history = {k: v for k, v in HISTORY_REQUEST["history"].items() if k != "task"}
    with pytest.raises(OrchStatusCodecError) as task:
        decode_request({**HISTORY_REQUEST, "history": history})
    assert str(task.value) == "E-INPUT: request field history.task is missing or has the wrong type"


def test_encode_rejects_out_of_i64_ints():
    base = decode_request(LIST_REQUEST)
    for change in (
        {"events": 2**63},
        {"now_wall": 2**63},
        {"event_walls": (("T-A", (2**63,)),)},
        {"tasks": ({"n": 2**63},)},
    ):
        bad = OrchStatusRequest(**{**base.__dict__, **change})
        with pytest.raises(ValueError):
            encode_request(bad)


def test_large_int_walls_round_trip_byte_identical():
    payload = {**LIST_REQUEST, "now_wall": 9007199254740993, "event_walls": {"T-A": [2**63 - 1]}}
    raw = _wire(payload)
    assert encode_request(decode_request(raw)) == raw


def test_non_string_mapping_keys_are_invalid_json_on_encode_and_decode():
    base = decode_request(LIST_REQUEST)
    bad_row = OrchStatusRequest(**{**base.__dict__, "tasks": ({1: "x"},)})
    with pytest.raises(OrchStatusCodecError) as enc:
        encode_request(bad_row)
    assert str(enc.value) == "E-INPUT: invalid JSON"
    with pytest.raises(OrchStatusCodecError) as dec:
        decode_request({**LIST_REQUEST, "tasks": [{1: "x"}]})
    assert str(dec.value) == "E-INPUT: invalid JSON"


def test_decode_accepts_tuple_and_mapping_rows():
    from types import MappingProxyType

    payload = {
        **LIST_REQUEST,
        "tasks": tuple(MappingProxyType(row) for row in LIST_REQUEST["tasks"]),
        "verdicts": ({"task_id": "T-A", "rows": tuple(LIST_REQUEST["verdicts"][0]["rows"])},),
        "event_walls": MappingProxyType({"T-A": (7, 2.5)}),
    }
    request = decode_request(payload)
    assert isinstance(request.tasks[0], dict) and request.tasks[0]["task_id"] == "T-A"
    assert request.verdicts[0].rows[0]["gate"] == "review"
    assert request.event_walls == (("T-A", (7, 2.5)),)


def test_scalar_at_depth_129_is_invalid_json():
    def nested(layers: int) -> object:
        value: object = 1
        for _ in range(layers):
            value = [value]
        return value

    # Root object is depth 0, tasks list depth 1, row depth 2 and its "n"
    # value depth 3, so 125 lists put the scalar at depth 128 (accepted)
    # and 126 at depth 129.
    decode_request({**LIST_REQUEST, "tasks": [{"n": nested(125)}]})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        decode_request({**LIST_REQUEST, "tasks": [{"n": nested(126)}]})
    assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_encode_rejects_malformed_containers_as_bad_fields():
    list_base = decode_request(LIST_REQUEST)
    history_base = decode_request(HISTORY_REQUEST)
    cases = [
        ({"tasks": None}, "tasks"),
        ({"tasks": 123}, "tasks"),
        ({"verdicts": None}, "verdicts"),
        ({"verdicts": ({"task_id": "T-A", "rows": ()},)}, "verdicts"),
        ({"verdicts": (VerdictEntry(task_id="T-A", rows=None),)}, "verdicts rows"),
        ({"now_wall": "soon"}, "now_wall"),
        ({"now_wall": None}, "now_wall"),
        ({"now_wall": True}, "now_wall"),
        ({"event_walls": None}, "event_walls"),
        ({"event_walls": {"T-A": (1.0,)}}, "event_walls"),
        ({"event_walls": (("T-A", ("x",)),)}, "event_walls"),
        ({"event_walls": (("T-A",),)}, "event_walls"),
        ({"event_walls": ((123, (1.0,)),)}, "event_walls"),
    ]
    for change, name in cases:
        bad = OrchStatusRequest(**{**list_base.__dict__, **change})
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == f"E-INPUT: request field {name} is missing or has the wrong type"
    history_cases = [
        ({"task_id": "T-A", "task": None, "transitions": ()}, "history"),
        (
            HistoryRequest(task_id="T-A", task=None, transitions=None),
            "history.transitions",
        ),
        (HistoryRequest(task_id="T-A", task="x", transitions=()), "history.task"),
    ]
    for history, name in history_cases:
        bad = OrchStatusRequest(**{**history_base.__dict__, "history": history})
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == f"E-INPUT: request field {name} is missing or has the wrong type"


def test_encode_validation_order_and_nonfinite_message_match_rust():
    list_base = decode_request(LIST_REQUEST)
    # First-fault order mirrors decode: scalar field types (in header
    # order) beat row faults, so a bad scalar plus a bad row reports the
    # scalar, as decode does.
    bad_scalar_row = OrchStatusRequest(
        **{**list_base.__dict__, "events": "3", "tasks": (1,)}
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad_scalar_row)
    assert str(excinfo.value) == "E-INPUT: request field events is missing or has the wrong type"
    # A shared subtree first visited deep (pruned) must not mask a
    # non-string key on its shallow revisit: a verdict entry's rows are
    # checked before its duplicate task id, so invalid JSON beats the
    # duplicate check for that entry.
    shared: dict = {1: "x"}
    deep_chain: object = shared
    for _ in range(130):
        deep_chain = [deep_chain]
    dag_row = {"shallow": shared, "deep": deep_chain}
    bad_dag = OrchStatusRequest(
        **{
            **list_base.__dict__,
            "verdicts": (
                VerdictEntry(task_id="T-A", rows=()),
                VerdictEntry(task_id="T-A", rows=(dag_row,)),
            ),
        }
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad_dag)
    assert str(excinfo.value) == "E-INPUT: invalid JSON"
    # The list-mode history opposite-field check beats both the tasks
    # rows and any faults inside the history contents, and verdict rows
    # beat duplicate verdict ids.
    bad = OrchStatusRequest(
        **{
            **list_base.__dict__,
            "tasks": (1,),
            "history": HistoryRequest(task_id="T-A", task=None, transitions=()),
        }
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: request field history is missing or has the wrong type"
    bad = OrchStatusRequest(
        **{
            **list_base.__dict__,
            "verdicts": (
                VerdictEntry(task_id="T-A", rows=()),
                VerdictEntry(task_id="T-A", rows=(1,)),
            ),
        }
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: request field verdicts rows is missing or has the wrong type"
    # A non-finite float inside a row (or a wall) is the guest's distinct
    # non-finite message on encode, after the duplicate-lane check.
    bad = OrchStatusRequest(**{**list_base.__dict__, "tasks": ({"n": float("inf")},)})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: request contains a non-finite number"
    bad = OrchStatusRequest(**{**list_base.__dict__, "now_wall": float("nan")})
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: request contains a non-finite number"
    bad = OrchStatusRequest(
        **{**list_base.__dict__, "event_walls": (("T-A", (float("inf"),)), ("T-A", (1.0,)))}
    )
    with pytest.raises(OrchStatusCodecError) as excinfo:
        encode_request(bad)
    assert str(excinfo.value) == "E-INPUT: invalid JSON"


def test_encode_first_fault_matches_decode_for_combined_faults():
    from types import MappingProxyType

    list_base = decode_request(LIST_REQUEST)
    history_base = decode_request(HISTORY_REQUEST)
    cases = [
        # List mode reports the opposite-mode history field before any
        # fault inside its contents (a non-object transition here).
        (
            OrchStatusRequest(
                **{
                    **list_base.__dict__,
                    "history": HistoryRequest(task_id="T-A", task=None, transitions=(1,)),
                }
            ),
            "E-INPUT: request field history is missing or has the wrong type",
        ),
        # Scalar header fields beat history contents, as in decode.
        (
            OrchStatusRequest(
                **{
                    **history_base.__dict__,
                    "agent": 123,
                    "history": HistoryRequest(task_id="T-A", task="x", transitions=()),
                }
            ),
            "E-INPUT: request field agent is missing or has the wrong type",
        ),
        # An unknown mode is rejected before the mode's own rows.
        (
            OrchStatusRequest(**{**list_base.__dict__, "mode": "bogus", "tasks": (1,)}),
            'E-INPUT: request field mode must be "list" or "history"',
        ),
        (
            OrchStatusRequest(**{**list_base.__dict__, "events": 2**63}),
            "E-INPUT: invalid JSON",
        ),
        (
            OrchStatusRequest(
                **{**list_base.__dict__, "tasks": ({"n": [MappingProxyType({"a": 1})]},)}
            ),
            "E-INPUT: invalid JSON",
        ),
    ]
    for bad, message in cases:
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(bad)
        assert str(excinfo.value) == message
    # A top-level MappingProxy row is converted shallowly, like decode,
    # and round-trips; only nested non-dict mappings are rejected.
    proxied = OrchStatusRequest(
        **{**list_base.__dict__, "tasks": (MappingProxyType({"task_id": "T-A"}),)}
    )
    assert decode_request(encode_request(proxied)).tasks == ({"task_id": "T-A"},)


def test_encode_history_task_depth_boundary_matches_guest():
    def nested(layers, leaf):
        value = leaf
        for _ in range(layers):
            value = [value]
        return value

    history_base = decode_request(HISTORY_REQUEST)

    def with_task(task):
        return OrchStatusRequest(
            **{
                **history_base.__dict__,
                "history": HistoryRequest(task_id="T-A", task=task, transitions=()),
            }
        )

    # History task object is depth 2, its "n" value depth 3: 125 nested
    # lists put the scalar at 128 (accepted), 126 at 129 (invalid JSON);
    # an empty dict at 128 is accepted, at 129 is not.
    encode_request(with_task({"n": nested(125, 1)}))
    encode_request(with_task({"n": nested(125, {})}))
    for task in (
        {"n": nested(126, 1)},
        {"n": nested(126, {})},
        {"n": nested(125, {1: "x"})},
    ):
        with pytest.raises(OrchStatusCodecError) as excinfo:
            encode_request(with_task(task))
        assert str(excinfo.value) == "E-INPUT: invalid JSON"
