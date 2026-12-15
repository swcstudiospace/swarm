"""Strict XML envelope (swarm.tool_envelope): round-trip and rejection paths."""
import pytest

from swarm.tool_envelope import (
    MAX_ENVELOPE_BYTES,
    EnvelopeError,
    EnvelopeTooLarge,
    parse_envelope,
    render_envelope,
)

_ERROR = {
    "code": "E_TIMEOUT",
    "category": "retryable",
    "retryable": "true",
    "side_effects": "not-applied",
    "message": "timed out",
}


def test_round_trip_succeeded_with_result_correlation_evidence():
    rendered = render_envelope(
        tool_name="search",
        owner="agent-a",
        status="succeeded",
        result="found 3 hits",
        correlation={"phase": "plan", "step": "2", "worker": "w1", "attempt": "1"},
        evidence=[("log", "run/42.log"), ("artifact", "out.json")],
    )
    parsed = parse_envelope(rendered)
    assert parsed["status"] == "succeeded"
    assert parsed["tool"] == {"name": "search", "owner": "agent-a"}
    assert parsed["correlation"] == {
        "phase": "plan",
        "step": "2",
        "worker": "w1",
        "attempt": "1",
    }
    assert parsed["result"] == "found 3 hits"
    assert parsed["error"] is None
    assert parsed["evidence"] == [
        {"kind": "log", "ref": "run/42.log"},
        {"kind": "artifact", "ref": "out.json"},
    ]


def test_escaping_round_trips_exactly():
    payload = "<tag attr=\"v\">\x26'\" text \x26amp; done"
    rendered = render_envelope(
        tool_name="weird <tool> \x26 \"co\"",
        owner="o'\x26w",
        status="succeeded",
        result=payload,
    )
    parsed = parse_envelope(rendered)
    assert parsed["result"] == payload
    assert parsed["tool"] == {"name": "weird <tool> \x26 \"co\"", "owner": "o'\x26w"}


def test_failed_status_requires_error():
    with pytest.raises(ValueError):
        render_envelope(tool_name="search", status="failed")
    hand_made = (
        "<TOOL_ENVELOPE version=\"1\">"
        "<STATUS>failed</STATUS>"
        "<TOOL name=\"search\"/>"
        "</TOOL_ENVELOPE>"
    )
    with pytest.raises(EnvelopeError):
        parse_envelope(hand_made)
    with pytest.raises(ValueError):
        render_envelope(tool_name="search", status="succeeded", error=_ERROR)


def test_failed_round_trip_carries_error():
    parsed = parse_envelope(
        render_envelope(tool_name="search", status="timed_out", error=_ERROR)
    )
    assert parsed["status"] == "timed_out"
    assert parsed["error"] == _ERROR
    assert parsed["result"] is None


def test_malformed_payloads_raise():
    doctype = (
        "<!DOCTYPE TOOL_ENVELOPE [<!ENTITY x \"y\">]>"
        "<TOOL_ENVELOPE version=\"1\"><STATUS>succeeded</STATUS>"
        "<TOOL name=\"t\"/></TOOL_ENVELOPE>"
    )
    with pytest.raises(EnvelopeError):
        parse_envelope(doctype)
    unknown_root = "<OTHER version=\"1\"></OTHER>"
    with pytest.raises(EnvelopeError):
        parse_envelope(unknown_root)
    duplicate_status = (
        "<TOOL_ENVELOPE version=\"1\">"
        "<STATUS>succeeded</STATUS>"
        "<STATUS>succeeded</STATUS>"
        "<TOOL name=\"t\"/></TOOL_ENVELOPE>"
    )
    with pytest.raises(EnvelopeError):
        parse_envelope(duplicate_status)
    with pytest.raises(EnvelopeError):
        parse_envelope("not xml at all")


def test_oversized_result_raises_too_large():
    with pytest.raises(EnvelopeTooLarge):
        render_envelope(
            tool_name="search",
            status="succeeded",
            result="x" * (MAX_ENVELOPE_BYTES + 1),
        )


def test_excess_depth_raises():
    nested = "<A>" * 25 + "deep" + "</A>" * 25
    hand_made = (
        "<TOOL_ENVELOPE version=\"1\">"
        "<STATUS>succeeded</STATUS>"
        "<TOOL name=\"t\"/>"
        "<RESULT>" + nested + "</RESULT>"
        "</TOOL_ENVELOPE>"
    )
    with pytest.raises(EnvelopeError):
        parse_envelope(hand_made)


def test_deeply_nested_raises_malformed_not_recursion():
    nested = "<A>" * 5000 + "deep" + "</A>" * 5000
    hand_made = (
        "<TOOL_ENVELOPE version=\"1\">"
        "<STATUS>succeeded</STATUS>"
        "<TOOL name=\"t\"/>"
        "<RESULT>" + nested + "</RESULT>"
        "</TOOL_ENVELOPE>"
    )
    with pytest.raises(EnvelopeError):
        parse_envelope(hand_made)


def test_out_of_order_children_raise():
    hand_made = (
        "<TOOL_ENVELOPE version=\"1\">"
        "<TOOL name=\"t\"/>"
        "<STATUS>succeeded</STATUS>"
        "</TOOL_ENVELOPE>"
    )
    with pytest.raises(EnvelopeError):
        parse_envelope(hand_made)


@pytest.mark.parametrize("key", ["extra", "a b", 'x">', "category"])
def test_unknown_correlation_keys_raise_value_error(key):
    with pytest.raises(ValueError):
        render_envelope(tool_name="t", status="succeeded", correlation={key: "v"})


@pytest.mark.parametrize("key", ["extra", "a b", 'category="hitl-blocker" x'])
def test_unknown_error_keys_raise_value_error(key):
    with pytest.raises(ValueError):
        render_envelope(tool_name="t", status="failed", error={**_ERROR, key: "v"})
