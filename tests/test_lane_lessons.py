"""X2 hindsight write-back: admit / cite / supersede / empty / down. No live server.

Covers the PLAN's `tests/test_lane_lessons.py` contract: governance pass
admits, duplicate cites with no write, contradiction files a supersession
proposal leaving the old lesson untouched, empty outcomes write nothing,
and a down memory path yields UNAVAILABLE without failing unit close.
"""

import io
import json
import os
import sys
import urllib.error
from urllib.parse import urlparse

import pytest

from conftest import ROOT  # noqa: F401  (puts the checkout on sys.path)

from swarm import lane_lessons as ll
from swarm import memory as mem, store_capabilities, substrate_client
from swarm.errors import ErrorCode  # noqa: F401  (documents the fail-open taxonomy)

CORR = "corr-x2"
GID = "G1"


# --- fake substrate ---------------------------------------------------------------------------------
class _Resp(io.BytesIO):
    def __init__(self, body: str, status: int = 200):
        super().__init__(body.encode("utf-8"))
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeSubstrate:
    """Stands in for substrate_client._open: REST /memory (scripted replies), stateless MCP /mcp.

    `memory` is a list of `(http_status, body)`; the last reply repeats
    once the list is used up. `entries` is what `memory_search` answers;
    None means the MCP call fails (the store path is down).
    """

    def __init__(self, memory=(), entries=()):
        self.memory = list(memory)
        self.entries = entries
        self.calls: list[dict] = []

    def __call__(self, req, timeout=None):
        path = urlparse(req.full_url).path
        body = json.loads(req.data)
        self.calls.append({"path": path, "body": body})
        if path == "/memory":
            status, payload = self.memory.pop(0) if len(self.memory) > 1 else self.memory[0]
            return self._answer(req, status, payload if isinstance(payload, str) else json.dumps(payload))
        assert path == "/mcp", path
        assert body["params"]["name"] == "memory_search"
        if self.entries is None:
            return self._answer(req, 500, "boom")
        rpc = {"jsonrpc": "2.0", "id": body["id"], "result": {"content": [{"type": "text", "text": json.dumps(self.entries)}]}}
        return _Resp(json.dumps(rpc))

    @staticmethod
    def _answer(req, status, text):
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(text.encode("utf-8")))
        return _Resp(text, status)

    @property
    def writes(self):
        return [c["body"] for c in self.calls if c["path"] == "/memory"]


def result(outcome="accepted", reason="ok", verified=True, **extra):
    """A MemoryWriteResult as memory-write.ts / types.ts define it."""
    return {
        "outcome": outcome,
        "reason": reason,
        "remedy": f"remedy for {reason}",
        "verified_persisted": verified,
        "idempotency_key": "server-echo",
        "writer": "swarm-a05-be",
        **extra,
    }


def accepted(entry_id="mem_1", version=1):
    return (200, result(entry={"id": entry_id, "version": version, "kind": "fact"}))


def stored(entry_id="mem_old", subject="Flaky cache warmup", **kw):
    e = {"id": entry_id, "kind": "fact", "subject": subject, "scope": f"graph:{GID}", "text": f"lane lesson (retro): {subject}"}
    e.update(kw)
    return e


def outcome(**kw):
    o = {
        "verdict": "failed",
        "failure_mode": "Flaky cache warmup",
        "root_cause": "cold cache on the first lane run",
        "graph_id": GID,
        "node_id": "N1",
        "agent": "swarm-a05-be",
        "correlation_id": CORR,
        "task_id": "T1-be",
    }
    o.update(kw)
    return o


# Other test modules reload every `swarm*` module; pin the ones imported here
# so the module under test and the client the tests patch are the same objects.
_PINNED = {k: v for k, v in sys.modules.items() if k == "swarm" or k.startswith("swarm.")}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k, v in _PINNED.items():
        monkeypatch.setitem(sys.modules, k, v)
    for k in [k for k in os.environ if k.startswith(("SUBSTRATE_", "SWARM_"))]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    monkeypatch.setenv("SUBSTRATE_TOKEN", "sekrit-token-value")
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    substrate_client.reset()
    store_capabilities.reset()  # isolation: the X1 map is process-global
    yield
    substrate_client.reset()
    store_capabilities.reset()


@pytest.fixture()
def serve(monkeypatch):
    def _serve(**kw):
        fake = FakeSubstrate(**kw)
        monkeypatch.setattr(substrate_client, "_open", fake)
        return fake

    return _serve


# --- build_candidate --------------------------------------------------------------------------------
def test_build_candidate_structured():
    cand = ll.build_candidate(outcome())
    assert cand is not None
    assert cand.kind == "retro"
    assert cand.scope == "graph"
    assert cand.subject == "flaky cache warmup"
    assert "Flaky cache warmup" in cand.text and "cold cache" in cand.text
    assert not cand.summarized and len(cand.text) <= ll.TEXT_CAP
    assert (cand.graph_id, cand.node_id, cand.agent) == (GID, "N1", "swarm-a05-be")


def test_build_candidate_pattern_kind():
    cand = ll.build_candidate(outcome(verdict="passed", failure_mode="", root_cause="", pattern="Seed the cache before the lane run"))
    assert cand is not None and cand.kind == "pattern"
    assert cand.subject == "seed the cache before the lane run"


def test_build_candidate_empty_is_nothing():
    assert ll.build_candidate({"verdict": "passed"}) is None
    assert ll.build_candidate({}) is None


def test_build_candidate_summarizes_to_cap():
    cand = ll.build_candidate(outcome(root_cause="r" * 5000))
    assert cand is not None and cand.summarized
    assert len(cand.text) <= ll.TEXT_CAP and "summarized" in cand.text


# --- offer ------------------------------------------------------------------------------------------
def test_offer_admitted(serve):
    fake = serve(memory=[accepted()], entries=[])
    res = ll.offer(ll.build_candidate(outcome()))
    assert res.state == ll.ADMITTED and res.wrote and res.entry_id == "mem_1"
    body = fake.writes[0]
    assert body["kind"] == "fact" and body["scope"] == f"graph:{GID}"
    assert body["subject"] == "flaky cache warmup"


def test_offer_duplicate_cited_no_write(serve):
    fake = serve(memory=[accepted()], entries=[stored(subject="FLAKY cache  Warmup")])
    res = ll.offer(ll.build_candidate(outcome()))
    assert res.state == ll.CITED and not res.wrote and res.entry_id == "mem_old"
    assert fake.writes == []


def test_offer_contradiction_files_supersession_old_untouched(serve):
    fake = serve(memory=[accepted(entry_id="mem_2")], entries=[stored()])
    cand = ll.build_candidate(outcome(supersedes="mem_old"))
    assert cand is not None
    res = ll.offer(cand)
    assert res.state == ll.SUPERSESSION_CANDIDATE and res.wrote
    assert (res.entry_id, res.supersedes) == ("mem_2", "mem_old")
    assert len(fake.writes) == 1 and "supersedes mem_old" in fake.writes[0]["text"]
    assert {c["path"] for c in fake.calls} <= {"/memory", "/mcp"}  # no update/delete of mem_old


def test_offer_empty_writes_nothing():
    def _boom(*a, **k):
        raise AssertionError("no search or write on an empty outcome")

    res = ll.offer(None, search=_boom, write=_boom)
    assert res.state == ll.EMPTY and not res.wrote


def test_offer_known_down_skips_without_write(serve, monkeypatch):
    """Known-down memory skips with no POST: X1 map down, or the substrate off."""
    store_capabilities.report_outcome("memory", False, "unreachable")
    store_capabilities.report_outcome("memory", False, "unreachable")
    assert store_capabilities.get("memory") == "down"
    fake = serve(memory=[accepted()], entries=[])
    res = ll.offer(ll.build_candidate(outcome()))
    assert res.state == ll.UNAVAILABLE and not res.wrote  # close unaffected
    assert fake.calls == []  # neither the search nor the write went out
    # Off (no URL) skips too, even with a clean map.
    store_capabilities.reset()
    monkeypatch.delenv("SUBSTRATE_URL")
    fake = serve(memory=[accepted()], entries=[])
    res = ll.offer(ll.build_candidate(outcome()))
    assert res.state == ll.UNAVAILABLE and not res.wrote
    assert fake.calls == []


def test_offer_socket_dead_mid_flight_is_unknown_wrote(monkeypatch):
    """Socket dead mid-flight with the URL set: the POST went out, result UNKNOWN."""
    monkeypatch.setattr(substrate_client, "_open", lambda *a, **k: (_ for _ in ()).throw(OSError("socket")))
    res = ll.offer(ll.build_candidate(outcome()))
    assert res.state == ll.UNAVAILABLE and res.wrote  # close unaffected; retry-safe by key


@pytest.mark.parametrize(
    "reply,state",
    [
        ((200, result("quarantined", "gate.dirty", verified=False)), ll.QUARANTINED),
        ((200, result("conflict", "review.required", verified=False)), ll.PROPOSAL),
        ((409, result("conflict", "version.stale", verified=False)), ll.CONFLICT),
        ((202, result(reason="ok", verified=False)), ll.UNAVAILABLE),
    ],
)
def test_offer_maps_governance_outcomes(serve, reply, state):
    serve(memory=[reply], entries=[])
    res = ll.offer(ll.build_candidate(outcome()))
    assert res.state == state and res.wrote


def test_offer_retry_safe_key(serve):
    cand = ll.build_candidate(outcome())
    assert cand is not None
    serve(memory=[accepted()], entries=[])
    first = ll.offer(cand)
    serve(memory=[accepted()], entries=[])
    second = ll.offer(cand)
    expected = mem.idempotency_key(CORR, "T1-be", 1, "fact", f"graph:{GID}", cand.text, subject=cand.subject)
    assert first.idempotency_key == second.idempotency_key == expected
