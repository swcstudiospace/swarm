"""PR-4 tagged-shape enforcement in `swarm.tool_registry.call_tool` (SPE-49784 / SPE-49785).

The scheme (docs/xml-tag-scheme.md) defines the tagged shape at the call boundary as the layer-3
`<TOOL_ENVELOPE version="1">` result envelope: definitions and inputs stay JSON, XML is the envelope.
Before PR-4 the envelope was an opt-in adapter at individual callers and `call_tool` never consulted
the scheme, so a call could succeed end-to-end with no tagged shape produced or checked anywhere.
These tests pin the enforcement that replaced that legacy untagged path:

- a conforming (tagged) call succeeds end-to-end and its result round-trips through its envelope;
- an untagged input (a non-object payload) is refused with INVALID_INPUT and the refusal, with its
  reason, is recorded in the `swarm.tool.call` audit row;
- a malformed tagged input (XML that fails the strict envelope parser) is refused with the parser's
  own reason and recorded the same way;
- a well-formed envelope offered as an *input* is refused (it is a call result, not a call input).
"""
from __future__ import annotations

import json

import pytest

from swarm import tool_registry
from swarm.tool_envelope import parse_envelope, render_call_result

TOOL = "orch_registry_ping"  # A01, READ tier, handler swarm.tools.orch_registry_ping:call
CALLER = "A01"


@pytest.fixture()
def state(tmp_path, monkeypatch):
    """An isolated swarm state dir so the audit row is written (SEC-03: rows land when the dir exists)."""
    state_dir = tmp_path / ".swarm"
    state_dir.mkdir()
    monkeypatch.setenv("SWARM_DIR", str(state_dir))
    return state_dir


def _audit_rows(state_dir) -> list[dict]:
    path = state_dir / "events.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row for row in rows if row.get("type") == "swarm.tool.call"]


def test_a_tagged_call_succeeds_and_its_result_round_trips(state):
    data = tool_registry.load_document()
    result = tool_registry.call_tool(TOOL, CALLER, {"token": "ping"}, data=data)
    assert result["state"] == "SUCCESS"
    parsed = parse_envelope(render_call_result(TOOL, CALLER, result))
    assert parsed["status"] == "succeeded"
    assert json.loads(parsed["result"]) == result


def test_an_untagged_input_is_refused_and_recorded(state):
    data = tool_registry.load_document()
    result = tool_registry.call_tool(TOOL, CALLER, "token=ping", data=data)
    assert result["state"] == "INVALID_INPUT"
    assert result["field"] == "payload"
    rows = _audit_rows(state)
    assert len(rows) == 1
    body = rows[0]["payload"]
    assert body["tool"] == TOOL and body["caller"] == CALLER
    assert body["state"] == "INVALID_INPUT" and body["error_state"] == "INVALID_INPUT"
    assert body["reason"] == "payload must be an object"


def test_a_malformed_tagged_input_is_refused_with_the_parser_reason_and_recorded(state):
    data = tool_registry.load_document()
    malformed = '<TOOL_ENVELOPE version="1"><STATUS>succeeded</STATUS>'
    result = tool_registry.call_tool(TOOL, CALLER, malformed, data=data)
    assert result["state"] == "INVALID_INPUT"
    assert result["field"] == "payload"
    assert result["message"].startswith("malformed tagged input: ")
    rows = _audit_rows(state)
    assert len(rows) == 1
    body = rows[0]["payload"]
    assert body["state"] == "INVALID_INPUT"
    assert body["reason"] == result["message"][:200]


def test_a_well_formed_envelope_is_a_result_not_an_input(state):
    data = tool_registry.load_document()
    envelope = render_call_result(TOOL, CALLER, {"state": "SUCCESS", "token": "ping", "owner": "A01"})
    result = tool_registry.call_tool(TOOL, CALLER, envelope, data=data)
    assert result["state"] == "INVALID_INPUT"
    assert "not a call input" in result["message"]
    rows = _audit_rows(state)
    assert len(rows) == 1
    assert rows[0]["payload"]["reason"] == result["message"][:200]


def test_forbidden_markup_in_a_tagged_input_is_refused_and_recorded(state):
    data = tool_registry.load_document()
    hostile = (
        '<?xml version="1.0"?><!DOCTYPE TOOL_ENVELOPE [<!ENTITY x "y">]>'
        '<TOOL_ENVELOPE version="1"><STATUS>succeeded</STATUS><TOOL name="orch_registry_ping"/></TOOL_ENVELOPE>'
    )
    result = tool_registry.call_tool(TOOL, CALLER, hostile, data=data)
    assert result["state"] == "INVALID_INPUT"
    assert "malformed tagged input" in result["message"]
    rows = _audit_rows(state)
    assert len(rows) == 1
    assert rows[0]["payload"]["state"] == "INVALID_INPUT"


def test_the_audit_reason_never_carries_a_payload_value(state):
    """The reason field is registry text (schema/parser/caller), bounded and redacted — never payload data."""
    data = tool_registry.load_document()
    secret_shaped = "sk-live-1234567890abcdef"
    result = tool_registry.call_tool(TOOL, CALLER, {"token": 5, "extra": secret_shaped}, data=data)
    assert result["state"] == "INVALID_INPUT"
    rows = _audit_rows(state)
    assert len(rows) == 1
    assert secret_shaped not in json.dumps(rows[0])


def test_a_handler_echoed_value_never_reaches_the_audit_reason(state):
    """Regression (review round 2, shadow finding F-1): a handler that echoes a payload value into its
    INVALID_INPUT message (here: an unknown task id) must not leak that value into the audit row's reason —
    reason is captured for registry-produced refusals only. The bot's first fix gated on
    seen["handler_invoked"], which nothing set; _call_tool now sets it at the handler boundary."""
    marker = "MARKER-XYZZY-123"
    result = tool_registry.call_tool(
        "shared_status_report", CALLER, {"task_id": marker, "kind": "progress", "step": "s"}
    )
    assert result["state"] == "INVALID_INPUT" and marker in result["message"]
    rows = _audit_rows(state)
    assert len(rows) == 1
    body = rows[0]["payload"]
    assert "reason" not in body
    assert marker not in json.dumps(body)


def test_a_result_whose_message_carries_control_characters_still_reports_the_handler_state():
    """Regression (CI round 1 on this PR): a handler that echoes adversarial input (NUL, ESC) into a failure
    message renders an envelope whose raw <ERROR> text is not well-formed XML 1.0. Enforcement verifies the
    XML-safe rendering (U+FFFD in place of the forbidden characters) and reports the handler's own result
    unaltered — refusing it would misreport a working tool as crashed (the roster robustness contract)."""
    result = {"state": "DEPENDENCY_UNAVAILABLE", "message": "bad input \x00\x1b[31m in field"}
    assert tool_registry._enforce_tagged_result("t", "A01", result) == result
    ok = {"state": "SUCCESS", "note": "echo \x00\x1b", "n": 1}
    assert tool_registry._enforce_tagged_result("t", "A01", ok) == ok


def test_enforcement_refusal_is_itself_audited(state, monkeypatch):
    """A result that cannot be carried in a conforming envelope is refused, and the refusal is the audited state."""
    import swarm.tool_envelope as envelope_module

    data = tool_registry.load_document()
    real_render = envelope_module.render_call_result

    def broken_render(name, caller, result, **kw):
        return "<TOOL_ENVELOPE version=\"1\"><STATUS>not-a-status</STATUS></TOOL_ENVELOPE>"

    monkeypatch.setattr(envelope_module, "render_call_result", broken_render)
    try:
        result = tool_registry.call_tool(TOOL, CALLER, {"token": "ping"}, data=data)
    finally:
        monkeypatch.setattr(envelope_module, "render_call_result", real_render)
    assert result["state"] == "DEPENDENCY_UNAVAILABLE"
    assert "does not conform to the XML tag scheme" in result["message"]
    rows = _audit_rows(state)
    assert len(rows) == 1
    body = rows[0]["payload"]
    assert body["tool"] == TOOL and body["caller"] == CALLER
    assert body["state"] == "DEPENDENCY_UNAVAILABLE" and body["error_state"] == "DEPENDENCY_UNAVAILABLE"


def test_non_envelope_render_error_is_refused_and_audited(state, monkeypatch):
    """A non-EnvelopeError render failure (e.g. TypeError serializing an unusual result) is still a fail-closed refusal, audited as such."""
    import swarm.tool_envelope as envelope_module

    data = tool_registry.load_document()

    def exploding_render(name, caller, result, **kw):
        raise TypeError("cannot serialize result")

    monkeypatch.setattr(envelope_module, "render_call_result", exploding_render)
    result = tool_registry.call_tool(TOOL, CALLER, {"token": "ping"}, data=data)
    assert result["state"] == "DEPENDENCY_UNAVAILABLE"
    assert "does not conform to the XML tag scheme" in result["message"]
    rows = _audit_rows(state)
    assert len(rows) == 1
    assert rows[0]["payload"]["state"] == "DEPENDENCY_UNAVAILABLE"
