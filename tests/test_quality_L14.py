"""Quality lane L14 (swarm tools and helpers).

P5-09: direct calls with a missing or unknown key return INVALID_INPUT instead of raising KeyError.
P5-19: a substrate request failure is logged with its exception class, never its value.
"""

from __future__ import annotations

import logging

import pytest

from swarm import substrate_client
from swarm.tools import a03_tools, a15_tools


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"from_status": "bogus", "to_status": "accepted"}, "from_status"),
        ({"from_status": "proposed"}, "to_status"),
    ],
)
def test_adr_transition_direct_call_bad_input_is_invalid_input(payload: dict, field: str) -> None:
    result = a03_tools.adr_transition(payload)
    assert result["state"] == "INVALID_INPUT"
    assert result["field"] == field


def test_adr_transition_valid_direct_call_still_answers() -> None:
    assert a03_tools.adr_transition({"from_status": "proposed", "to_status": "accepted"})["allowed"] is True


def test_nfr_allocation_missing_bindings_is_invalid_input() -> None:
    result = a03_tools.nfr_allocation({"nfrs": []})
    assert result == {"state": "INVALID_INPUT", "field": "bindings", "message": "bindings is required"}


def test_docs_handler_missing_required_key_is_invalid_input() -> None:
    result = a15_tools.docs_link_targets({"links": []})
    assert result == {"state": "INVALID_INPUT", "field": "files", "message": "files is required"}


def test_respond_probe_still_answers_before_the_required_check() -> None:
    assert a15_tools.docs_link_targets({"probe": "partial"})["state"] == "PARTIAL_SUCCESS"


def test_request_failure_logs_the_exception_class_not_its_value(monkeypatch, caplog) -> None:
    secret = "reply-body-with-secret"

    def refuse(*args: object, **kwargs: object) -> None:
        raise TimeoutError(secret)

    monkeypatch.setattr(substrate_client, "_down_until", 0.0)
    monkeypatch.setattr(substrate_client, "_open", refuse)
    caplog.set_level(logging.DEBUG, logger="swarm.substrate_client")
    got = substrate_client.rest_post("/events", {"a": 1}, {"SUBSTRATE_URL": "http://substrate.test"})
    assert got is None
    messages = [r.getMessage() for r in caplog.records if r.name == "swarm.substrate_client"]
    assert any("TimeoutError" in m for m in messages), messages
    assert all(secret not in m for m in messages)
