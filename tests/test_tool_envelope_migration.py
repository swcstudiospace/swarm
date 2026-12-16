"""Every registry tool's call result renders as a strict TOOL_ENVELOPE and round-trips (spec n4)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarm.tool_envelope import (
    MAX_ENVELOPE_BYTES,
    output_format,
    parse_envelope,
    render_call_result,
)
from swarm.tool_registry import iter_entries, load_document

ROOT = Path(__file__).resolve().parents[1]
_TOOLS = [
    (str(t["name"]), (t.get("owner") or "A01"))
    for _c, t in iter_entries(load_document())
    if isinstance(t, dict) and t.get("name")
]


def test_registry_is_non_trivial():
    assert len(_TOOLS) > 300


@pytest.mark.parametrize(("name", "owner"), _TOOLS)
def test_every_tool_result_round_trips(name, owner):
    ok = parse_envelope(render_call_result(name, str(owner), {"state": "SUCCESS", "n": 1, "msg": "a<b>&\u00e9"}))
    assert ok["status"] == "succeeded"
    assert ok["tool"]["name"] == name
    assert json.loads(ok["result"]) == {"msg": "a<b>&\u00e9", "n": 1, "state": "SUCCESS"}
    bad = parse_envelope(render_call_result(name, str(owner), {"state": "INVALID_INPUT", "message": "x"}))
    assert bad["status"] == "rejected"
    assert bad["error"]["code"] == "INVALID_INPUT"


@pytest.mark.parametrize(
    ("state", "status", "category", "retryable"),
    [
        ("TIMEOUT", "timed_out", "retryable", "true"),
        ("INVALID_INPUT", "rejected", "needs-fix", "false"),
        ("UNAUTHORIZED", "rejected", "hitl-blocker", "false"),
        ("DEPENDENCY_UNAVAILABLE", "failed", "retryable", "true"),
        ("SOMETHING_NEW", "failed", "needs-fix", "false"),
    ],
)
def test_failure_states_map_to_error_taxonomy(state, status, category, retryable):
    parsed = parse_envelope(render_call_result("t", "A05", {"state": state, "message": "boom"}))
    assert parsed["status"] == status
    assert parsed["error"]["category"] == category
    assert parsed["error"]["retryable"] == retryable
    assert parsed["error"]["message"] == "boom"


def test_partial_success_stays_succeeded_and_keeps_fields():
    parsed = parse_envelope(render_call_result("t", "A05", {"state": "PARTIAL_SUCCESS", "completed_fraction": 0.5}))
    assert parsed["status"] == "succeeded"
    assert json.loads(parsed["result"])["completed_fraction"] == 0.5


def test_missing_or_non_string_state_is_a_dependency_failure():
    for result in ({}, {"state": 3}):
        assert parse_envelope(render_call_result("t", "A05", result))["error"]["code"] == "DEPENDENCY_UNAVAILABLE"


def test_oversized_result_is_withheld_not_truncated():
    huge = {"state": "SUCCESS", "blob": "x" * (MAX_ENVELOPE_BYTES + 10)}
    parsed = parse_envelope(render_call_result("t", "A05", huge))
    body = json.loads(parsed["result"])
    assert parsed["status"] == "succeeded"
    assert body["output_withheld"] is True
    assert "blob" not in body


def test_correlation_and_caller_recorded_as_evidence():
    parsed = parse_envelope(render_call_result("t", "A05", {"state": "SUCCESS"}, correlation_id="c-1"))
    assert {"kind": "caller", "ref": "A05"} in parsed["evidence"]
    assert {"kind": "correlation", "ref": "c-1"} in parsed["evidence"]


def test_output_format_resolution():
    assert output_format(None, {}) == "json"
    assert output_format(None, {"SWARM_TOOL_OUTPUT_FORMAT": "XML"}) == "xml"
    assert output_format("json", {"SWARM_TOOL_OUTPUT_FORMAT": "xml"}) == "json"
    with pytest.raises(ValueError):
        output_format("yaml", {})
    with pytest.raises(ValueError):
        output_format(None, {"SWARM_TOOL_OUTPUT_FORMAT": "xmll"})


def test_output_format_default_is_the_callers_and_env_and_explicit_still_win():
    assert output_format(None, {}, default="xml") == "xml"
    assert output_format(None, {"SWARM_TOOL_OUTPUT_FORMAT": "json"}, default="xml") == "json"
    assert output_format("json", {}, default="xml") == "json"


def test_a_failure_envelope_carries_the_whole_result_so_no_field_is_lost():
    result = {"state": "UNAUTHORIZED", "caller": "A05", "target": "req_gwt_check", "reason": "not a permitted caller"}
    parsed = parse_envelope(render_call_result("req_gwt_check", "A05", result))
    assert parsed["status"] == "rejected" and parsed["error"]["code"] == "UNAUTHORIZED"
    assert json.loads(parsed["result"]) == result
    # a result that cannot be serialized still renders its structured error, just without a payload
    unserializable = parse_envelope(render_call_result("t", "A05", {"state": "TIMEOUT", "token": object()}))
    assert unserializable["result"] is None and unserializable["error"]["code"] == "TIMEOUT"


def _call(*extra, env=None):
    import os

    return subprocess.run(
        [sys.executable, "-m", "swarm.tool_registry", "call", "--name", "__nope__", "--caller", "A01", *extra],
        capture_output=True, text=True, cwd=ROOT, env={**os.environ, **(env or {})},
    )


def test_cli_json_default_is_unchanged_and_xml_is_opt_in():
    plain = _call()
    assert json.loads(plain.stdout)["state"] in {"INVALID_INPUT", "DEPENDENCY_UNAVAILABLE", "UNAUTHORIZED"}
    assert "TOOL_ENVELOPE" not in plain.stdout
    xml = _call("--output-format", "xml")
    assert parse_envelope(xml.stdout.strip())["tool"]["name"] == "__nope__"
    via_env = _call(env={"SWARM_TOOL_OUTPUT_FORMAT": "xml"})
    assert "TOOL_ENVELOPE" in via_env.stdout
    assert _call(env={"SWARM_TOOL_OUTPUT_FORMAT": "bogus"}).returncode == 2
