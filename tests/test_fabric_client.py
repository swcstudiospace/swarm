"""Phase 4 plumbing (SPE-47417): the governed Substrate client path.

The laws under test: a governed memory write is impossible without run +
verdict provenance (refused before any transport call); a provenanced
write binds run + task into the write's idempotency identity and records
itself, provenance included, on the runlog; the closed EVENT_KINDS
vocabulary is never widened (unmapped types refused, new concepts ride as
payload.action); reads fail open and tool outcomes stay classified.
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
from urllib.parse import urlparse

import pytest

from swarm import ledger_gates, memory, runlog, substrate_client
from swarm import substrate_tee as tee_mod
from swarm.errors import ErrorCode, SwarmError
from swarm.fabric_client import GovernedClient, Provenance

TOKEN = "test-token"
CORR = "corr-p4"
REPO = "acme/widgets"
VERDICT = {"gate": "A09", "task_id": "T1-arch", "verdict": "pass"}
DIGEST = ledger_gates.record_digest(VERDICT)


class _Resp:
    def __init__(self, text, status=200):
        self._buf = io.BytesIO(text.encode("utf-8"))
        self.status = status

    def read(self, amt=-1):
        return self._buf.read(amt)

    def close(self):
        self._buf.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeSubstrate:
    """Stands in for substrate_client._open: REST /memory (scripted replies), /brief, MCP memory_search."""

    def __init__(self, memory=(), entries=(), brief="# Brief\n"):
        self.memory = list(memory)
        self.entries = list(entries)
        self.brief = brief
        self.calls: list[dict] = []

    def __call__(self, req, timeout=None):
        path = urlparse(req.full_url).path
        body = json.loads(req.data)
        self.calls.append({"path": path, "body": body})
        if path == "/memory":
            status, payload = self.memory.pop(0) if len(self.memory) > 1 else self.memory[0]
            return self._answer(req, status, payload if isinstance(payload, str) else json.dumps(payload))
        if path == "/brief":
            return self._answer(req, 200, self.brief)
        assert path == "/mcp", path
        rpc = {"jsonrpc": "2.0", "id": body["id"],
               "result": {"content": [{"type": "text", "text": json.dumps(self.entries)}]}}
        return _Resp(json.dumps(rpc))

    @staticmethod
    def _answer(req, status, text):
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(text.encode("utf-8")))
        return _Resp(text, status)

    @property
    def writes(self):
        return [c["body"] for c in self.calls if c["path"] == "/memory"]


def _result(outcome="accepted", reason="ok", verified=True, **extra):
    return {"outcome": outcome, "reason": reason, "remedy": f"remedy for {reason}",
            "verified_persisted": verified, "idempotency_key": "server-echo", "writer": "swarm-a01-orch", **extra}


def _accepted(version=1, entry_id="mem_1"):
    return (200, _result(entry={"id": entry_id, "version": version, "kind": "decision"}))


# Other test modules reload every `swarm*` module (see test_swarm_memory); pin the ones imported here.
_PINNED = {k: v for k, v in sys.modules.items() if k == "swarm" or k.startswith("swarm.")}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k, v in _PINNED.items():
        monkeypatch.setitem(sys.modules, k, v)
    for k in [k for k in os.environ if k.startswith(("SUBSTRATE_", "SWARM_"))]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    substrate_client.reset()
    tee_mod.reset()
    yield
    substrate_client.reset()
    tee_mod.reset()


@pytest.fixture()
def on(monkeypatch):
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    monkeypatch.setenv("SUBSTRATE_TOKEN", TOKEN)


@pytest.fixture()
def serve(monkeypatch, on):
    def _serve(**kw):
        fake = FakeSubstrate(**kw)
        monkeypatch.setattr(substrate_client, "_open", fake)
        return fake

    return _serve


@pytest.fixture()
def client(tmp_path):
    return GovernedClient(state_dir=tmp_path / "state")


def _provenance(**over):
    fields = {"run_id": CORR, "task_id": "T1-arch", "verdict_id": "verdict-1", "verdict_digest": DIGEST}
    fields.update(over)
    return Provenance(**fields)


def _no_open(monkeypatch):
    calls = []
    monkeypatch.setattr(substrate_client, "_open",
                        lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(OSError("socket")))
    return calls


# --- the provenance law: unprovenanced writes are refused before transport --------------------------------


def test_write_without_provenance_is_refused_before_transport(client, monkeypatch):
    calls = _no_open(monkeypatch)
    with pytest.raises(SwarmError) as caught:
        client.write_memory("decision", "repo", "use postgres", provenance=None, repo=REPO)
    assert caught.value.code is ErrorCode.E_INPUT
    assert calls == []  # nothing was sent


@pytest.mark.parametrize("over", [
    {"run_id": ""},
    {"task_id": "  "},
    {"verdict_id": ""},
    {"verdict_digest": "not-a-digest"},
    {"verdict_digest": "ab12"},  # a prefix of a digest is not a digest
    {"surface": "not-a-surface"},
])
def test_write_with_malformed_provenance_is_refused_before_transport(client, monkeypatch, over):
    calls = _no_open(monkeypatch)
    with pytest.raises(SwarmError) as caught:
        client.write_memory("decision", "repo", "use postgres", provenance=_provenance(**over), repo=REPO)
    assert caught.value.code is ErrorCode.E_INPUT
    assert calls == []


# --- a provenanced write: bound identity, governed outcome, provenance on the record -----------------------


def test_governed_write_binds_run_and_task_and_records_provenance(client, serve):
    fake = serve(memory=[_accepted()])
    got = client.write_memory("decision", "repo", "use postgres", provenance=_provenance(),
                              subject="db choice", repo=REPO)
    assert got.ok and got.recorded
    # run + task are bound into the write's idempotency identity by the memory machinery
    expected_key = memory.idempotency_key(CORR, "T1-arch", 1, "decision", f"repo:{REPO}", "use postgres",
                                          subject="db choice")
    assert fake.writes[0]["idempotency_key"] == expected_key == got.idempotency_key
    # the write is on the record chain with its full provenance
    records = [r for r in runlog.read_events(state_dir=client.state_dir) if r["type"] == "fabric.write"]
    assert len(records) == 1
    payload = records[0]["payload"]
    assert payload["action"] == "memory.write"
    assert payload["provenance"] == {"run_id": CORR, "task_id": "T1-arch", "verdict_id": "verdict-1",
                                     "verdict_digest": DIGEST}
    assert payload["status"] == memory.ACCEPTED and payload["ok"] is True
    assert records[0]["correlation_id"] == CORR and records[0]["task_id"] == "T1-arch"


def test_governed_write_denied_raises_policy_and_records_nothing_sent_as_done(client, serve):
    serve(memory=[(200, _result("denied", "grant.missing", verified=False))])
    with pytest.raises(SwarmError) as caught:
        client.write_memory("decision", "repo", "use postgres", provenance=_provenance(), repo=REPO)
    assert caught.value.code is ErrorCode.E_POLICY


def test_governed_write_unavailable_is_returned_not_raised(client):
    # substrate off: the memory door answers UNAVAILABLE (an unknown result), the client returns it, recorded.
    got = client.write_memory("retro", "global", "a lesson", provenance=_provenance())
    assert got.outcome.status == memory.UNAVAILABLE and got.ok is False
    assert got.recorded


# --- the closed vocabulary -----------------------------------------------------------------------------------


def test_event_kind_resolves_mapped_types_and_refuses_new_kinds(client):
    assert client.event_kind("fabric.write") == "note"
    assert client.event_kind("task.claimed") == "claim"
    with pytest.raises(SwarmError) as caught:
        client.event_kind("brand.new.kind")
    assert caught.value.code is ErrorCode.E_INPUT


def test_the_write_record_itself_rides_an_existing_kind_with_an_action(client, serve):
    # the pattern for new concepts: kind stays "note" (an existing kind); the concept rides as payload.action
    serve(memory=[_accepted()])
    client.write_memory("decision", "repo", "use postgres", provenance=_provenance(), repo=REPO)
    (record,) = [r for r in runlog.read_events(state_dir=client.state_dir) if r["type"] == "fabric.write"]
    assert tee_mod.kind_for(record["type"]) == "note"
    assert record["payload"]["action"] == "memory.write"


# --- reads: fail-open, classified ----------------------------------------------------------------------------


def test_reads_fail_open_when_substrate_is_off(client):
    assert client.read_memory("anything") == []
    assert client.run_context(REPO) == ""
    outcome = client.call_tool("memory_search", {"query": "x"})
    assert outcome.status == "off"


def test_reads_and_context_flow_when_substrate_answers(client, serve):
    serve(entries=[{"id": "mem_1", "kind": "fact", "text": "a fact"}], brief="# Brief\n- d1\n")
    assert client.read_memory("fact")[0]["id"] == "mem_1"
    assert client.run_context(REPO) == "# Brief\n- d1"
    outcome = client.call_tool("memory_search", {"query": "fact"})
    assert outcome.status == "ok"
