"""CDP-158-05 (Swarm adapter): a registry or MCP tool call produces one `tool.receipt`, behind the capture switch."""
from __future__ import annotations

import collections
import hashlib
import json
import os
from typing import Any

import pytest

from swarm import substrate_client, substrate_tee, tool_receipt, tool_registry, workspace


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch, tmp_path) -> list[tuple[str, dict[str, Any], str | None]]:
    sent: list[tuple[str, dict[str, Any], str | None]] = []

    def post(path: str, body: dict[str, Any], env: object = None, *, surface: str | None = None) -> tuple[int, str]:
        sent.append((path, body, surface))
        return 200, "{}"

    monkeypatch.setattr(substrate_client, "rest_post", post)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.invalid")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    ambient = ("SUBSTRATE_DISABLED", "SWARM_CORRELATION_ID", "SWARM_TASK_ID", "SWARM_AGENT_SESSION", "SWARM_AGENT",
               "SWARM_REPLICA", *filter(workspace.carries_token, list(os.environ)))
    collections.deque(map(lambda name: monkeypatch.delenv(name, raising=False), ambient), maxlen=0)
    monkeypatch.setenv("SUBSTRATE_TOKEN_SWARM_A01_ORCH", "a01-token")
    monkeypatch.setenv("SUBSTRATE_TOKEN_SWARM_A05_BE", "a05-token")
    return sent


def test_given_capture_on_when_a_registry_tool_is_called_then_a_swarm_receipt_carries_digests_only(posted, monkeypatch):
    monkeypatch.setenv("SUBSTRATE_CAPTURE_TOOLS", "on")
    result = tool_registry.call_tool("orch_registry_ping", "A01", {"token": "ping-value-1234"})
    tool_receipt.flush()
    receipts = [(path, body, surface) for path, body, surface in posted if body["payload"]["action"] == "tool.receipt"]
    assert len(receipts) == 1
    path, body, surface = receipts[0]
    payload = body["payload"]
    assert (path, surface, body["kind"], body["surface"]) == ("/events", "swarm-a01-orch", "tool.call", "swarm-a01-orch")
    assert payload["tool"] == "swarm_orch_registry_ping"  # substrate reads the member from the prefix
    assert payload["outcome"] == ("ok" if result["state"] == "SUCCESS" else "error")
    assert payload["args_keys"] == ["token"]
    assert payload["args_digest"] == hashlib.sha256(b'{"token":"ping-value-1234"}').hexdigest()
    assert "ping-value-1234" not in json.dumps(body)


def test_given_a_caller_who_is_not_permitted_when_the_call_is_refused_then_the_receipt_says_denied(posted, monkeypatch):
    monkeypatch.setenv("SUBSTRATE_CAPTURE_TOOLS", "1")
    tool_registry.call_tool("orch_registry_ping", "A05", {"token": "ping"})
    tool_receipt.flush()
    assert [body["payload"]["outcome"] for _path, body, _surface in posted] == ["denied"]


def test_given_capture_off_when_a_tool_is_called_then_nothing_is_sent(posted, monkeypatch):
    monkeypatch.delenv("SUBSTRATE_CAPTURE_TOOLS", raising=False)
    tool_registry.call_tool("orch_registry_ping", "A01", {"token": "ping"})
    tool_receipt.flush()
    assert posted == []


def test_given_the_server_is_broken_when_a_tool_is_called_then_the_call_answers_and_the_drop_is_counted(posted, monkeypatch):
    monkeypatch.setenv("SUBSTRATE_CAPTURE_TOOLS", "on")
    monkeypatch.setattr(substrate_client, "rest_post", lambda *a, **k: None)
    before = tool_receipt.dropped()
    result = tool_registry.call_tool("orch_registry_ping", "A01", {"token": "ping"})
    tool_receipt.flush()
    assert "state" in result
    assert tool_receipt.dropped() == before + 1


def test_given_only_the_runners_token_when_another_agent_calls_then_nothing_is_sent_with_it(posted, monkeypatch):
    monkeypatch.setenv("SUBSTRATE_CAPTURE_TOOLS", "on")
    monkeypatch.delenv("SUBSTRATE_TOKEN_SWARM_A05_BE")
    monkeypatch.setenv("SUBSTRATE_TOKEN", "a01-token")
    before = tool_receipt.dropped()
    tool_receipt.report("orch_registry_ping", "A05", {}, outcome="ok", duration_s=0.0)
    tool_receipt.flush()
    assert posted == []
    assert tool_receipt.dropped() == before + 1


def test_given_a_run_bound_to_a_graph_when_an_agent_session_calls_then_the_receipt_joins_the_tees_session(
        posted, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBSTRATE_CAPTURE_TOOLS", "on")
    substrate_tee.remember_graph_id("corr-1", "ut-abc-0123abcd", tmp_path)
    (tmp_path / ".swarm" / "latest_correlation").write_text("corr-1")  # the session has no SWARM_CORRELATION_ID
    tool_receipt.report("orch_registry_ping", "A05", {}, outcome="ok", duration_s=0.0)
    tool_receipt.flush()
    assert [(body["session_id"], body["graph_id"]) for _path, body, _surface in posted] == [
        ("A05@r0:ut-abc-0123abcd", "ut-abc-0123abcd")]
