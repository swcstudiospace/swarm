"""Golden-vector consumer (Python) for swarm.contract_vectors.v1 (U17).

Loads the single canonical file ``tests/fixtures/swarm_contract_vectors.json`` and
asserts every case against the Python mirror of the three contracts:

- ``swarm.orch_status_codec`` for the orch_status_invoke segment (U22 schema);
- the strict ``typed.rs`` version-payload rules (invalid cases must fail with the
  exact ``E-INPUT`` message fragment the Rust decoder produces);
- the ``NifError`` wire-string round-trip rules (known ``CODE: `` prefix typed,
  everything else verbatim ``Other``).

Run in-session without pytest via ``check_all()`` (see U17 EVIDENCE).
"""

from __future__ import annotations

import json
from pathlib import Path

from swarm.orch_status_codec import (
    OrchStatusCodecError,
    decode_reply_wire,
    decode_request,
    encode_reply_wire,
    encode_request,
)

ROOT = Path(__file__).resolve().parent.parent
VECTOR_PATH = ROOT / "tests" / "fixtures" / "swarm_contract_vectors.json"
SCHEMA_PATH = ROOT / "schemas" / "orch_status_invoke.v1.json"

_NIF_CODES = ("E-INTERNAL", "E-INPUT", "E-POLICY", "E-NOTFOUND")


def load_vectors(path: Path = VECTOR_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _version_outcome(case: dict) -> tuple[str, str]:
    """Mirror ``VersionPayload::from_value`` (typed.rs) check order exactly."""
    value = case["input"]
    if not isinstance(value, dict):
        return "E-INPUT", "version payload must be a JSON object"
    for key in value:
        if key not in ("api", "crate"):
            return "E-INPUT", f"unknown key in version payload: {key}"
    fields: dict[str, str] = {}
    for key in ("api", "crate"):
        if key not in value:
            return "E-INPUT", f"missing {key} in version payload"
        if not isinstance(value[key], str):
            return "E-INPUT", f"{key} must be a string"
        fields[key] = value[key]
    if fields["api"] != "swarm.nif.v1":
        return "E-INPUT", f"unexpected api version: {fields['api']}"
    if not fields["crate"].strip():
        return "E-INPUT", "crate version must not be empty"
    return "ok", json.dumps(fields, sort_keys=True)


def _typed_error_outcome(wire: str) -> tuple[str | None, str]:
    """Mirror ``NifError::from_wire``: known ``CODE: `` prefix, else verbatim."""
    for code in _NIF_CODES:
        prefix = f"{code}: "
        if wire.startswith(prefix):
            return code, wire[len(prefix) :]
    return None, wire


def check_version_cases(vectors: dict) -> None:
    for case in vectors["version_payload"]["cases"]:
        expect = case["expect"]
        outcome = _version_outcome(case)
        if expect["result"] == "ok":
            assert outcome[0] == "ok", f"{case['id']}: {outcome}"
            decoded = json.loads(outcome[1])
            assert decoded == {"api": expect["api"], "crate": expect["crate"]}, case["id"]
            # Re-encode like VersionPayload::encode: alphabetical keys, compact.
            assert json.dumps(case["input"], sort_keys=True, separators=(",", ":")) == (
                '{"api":"%s","crate":"%s"}' % (expect["api"], expect["crate"])
            ), case["id"]
        else:
            assert outcome[0] == expect["code"], f"{case['id']}: {outcome} != {expect}"
            assert expect["message_contains"] in outcome[1], f"{case['id']}: {outcome}"


def check_typed_errors(vectors: dict) -> None:
    for case in vectors["typed_errors"]:
        code, message = _typed_error_outcome(case["wire"])
        assert code == case["code"], f"{case['id']}: code {code} != {case['code']}"
        assert message == case["message"], f"{case['id']}: message {message!r}"
        rebuilt = f"{code}: {message}" if code else message
        assert rebuilt == case["wire"], f"{case['id']}: round-trip {rebuilt!r}"
        # The orch codec error type carries the same CODE: message wire format.
        if code is not None:
            assert str(OrchStatusCodecError(code, message)) == case["wire"], case["id"]


def check_orch_status(vectors: dict) -> None:
    section = vectors["orch_status_invoke"]
    for case in section["requests_valid"]:
        raw = json.dumps(case["input"], indent=2, ensure_ascii=True).encode("utf-8")
        request = decode_request(raw)
        assert encode_request(request) == raw, f"{case['id']}: byte round-trip"
        expect = case["expect"]
        assert request.mode == expect["mode"], case["id"]
        assert request.agent == expect["agent"], case["id"]
        assert request.correlation == expect["correlation"], case["id"]
        assert request.events == expect["events"], case["id"]
    for case in section["requests_invalid"]:
        try:
            decode_request(case["input"])
        except OrchStatusCodecError as exc:
            assert str(exc) == case["error"], case["id"]
            assert exc.code == case["error"].split(": ", 1)[0], case["id"]
        else:
            raise AssertionError(f"{case['id']}: expected OrchStatusCodecError")
    for case in section["reply_wire_valid"]:
        raw = json.dumps(case["input"], indent=2, ensure_ascii=True).encode("utf-8")
        reply = decode_reply_wire(raw)
        assert (reply.exit_code, reply.stdout) == (
            case["expect"]["exit_code"],
            case["expect"]["stdout"],
        ), case["id"]
        assert encode_reply_wire(reply) == raw, f"{case['id']}: byte round-trip"
    for case in section["reply_wire_invalid"]:
        raw = json.dumps(case["input"], ensure_ascii=True)
        try:
            decode_reply_wire(raw)
        except OrchStatusCodecError as exc:
            assert str(exc) == case["error"], case["id"]
        else:
            raise AssertionError(f"{case['id']}: expected OrchStatusCodecError")
    for case in section["errors"]:
        value = case["input"]
        assert set(value) == {"code", "message", "details", "handling"}, case["id"]
        assert value["message"].startswith(f"{value['code']}: "), case["id"]
        assert (
            str(OrchStatusCodecError(value["code"], value["message"][len(value["code"]) + 2 :]))
            == value["message"]
        ), case["id"]


def check_schema_spot(vectors: dict) -> None:
    """Every orch vector carries the U22 schema's required fields."""
    schema = load_vectors_schema()
    defs = schema["$defs"]
    section = vectors["orch_status_invoke"]
    request_required = defs["request"]["required"]
    for case in section["requests_valid"] + section["requests_invalid"]:
        if case["id"].startswith("orch_status.valid"):
            assert set(request_required) <= set(case["input"]), case["id"]
    for case in section["reply_wire_valid"]:
        assert set(defs["replyWire"]["required"]) <= set(case["input"]), case["id"]
        assert set(case["input"]) == set(defs["replyWire"]["required"]), case["id"]
    codes = defs["error"]["properties"]["code"]["enum"]
    for case in section["errors"]:
        assert set(defs["error"]["required"]) <= set(case["input"]), case["id"]
        assert case["input"]["code"] in codes, case["id"]


def load_vectors_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def check_all(path: Path = VECTOR_PATH) -> dict:
    vectors = load_vectors(path)
    assert vectors["schema"] == "swarm.contract_vectors.v1", vectors.get("schema")
    check_version_cases(vectors)
    check_typed_errors(vectors)
    check_orch_status(vectors)
    check_schema_spot(vectors)
    return vectors


def test_contract_vectors_python_consumer():
    check_all()
