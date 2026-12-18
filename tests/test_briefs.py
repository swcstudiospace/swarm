"""Phase 4 plumbing (SPE-47419): retrieval into subagent briefs.

The laws under test: one assembly path joins run-start context and the
recall pack; every degradation of either half is labelled in the brief's
degradations list, never silent; the brief is advisory and fail-open —
substrate off yields the empty brief with its degradations labelled, not
an exception.
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
from urllib.parse import urlparse

import pytest

from swarm import briefs, recall, substrate_client
from swarm import substrate_tee as tee_mod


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
    """Stands in for substrate_client._open: /brief answers `brief`; MCP tools answer by name.

    memory_search answers `entries`; docs_search answers a fresh docs
    reply and corpus_status a fresh manifest status (E9: the brief also
    measures the docs plane, so the fake must model it — fresh, so the
    full-brief test keeps its no-degradation expectation).
    """

    def __init__(self, entries=(), brief="# Run context\n- decided: postgres\n"):
        self.entries = list(entries)
        self.brief = brief

    def __call__(self, req, timeout=None):
        path = urlparse(req.full_url).path
        body = json.loads(req.data)
        if path == "/brief":
            return _Resp(self.brief)
        assert path == "/mcp", path
        tool = body["params"]["name"]
        if tool == "docs_search":
            payload = {"chunks": [{"title": "Recall guide", "source_url": "docs/recall.md", "heading_path": "",
                                   "commit": "abc", "snippet": "recall packs are advisory", "score": 1,
                                   "document_id": "d1", "chunk_id": "c1"}],
                       "corpus_root": "root1", "corpus_count": 3}
        elif tool == "corpus_status":
            from datetime import datetime, timezone
            payload = {"total": 3, "active": 3, "tombstoned": 0, "quarantined": 0,
                       "lastIngestAt": datetime.now(timezone.utc).isoformat(),
                       "lagSeconds": 0, "manifestVersion": 7}
        else:
            payload = self.entries
        rpc = {"jsonrpc": "2.0", "id": body["id"],
               "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
        return _Resp(json.dumps(rpc))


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
    recall.reset_cache()
    yield
    substrate_client.reset()
    tee_mod.reset()
    recall.reset_cache()


@pytest.fixture()
def serve(monkeypatch):
    def _serve(**kw):
        monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
        monkeypatch.setenv("SUBSTRATE_TOKEN", "test-token")
        fake = FakeSubstrate(**kw)
        monkeypatch.setattr(substrate_client, "_open", fake)
        return fake

    return _serve


ENTRY = {"id": "mem_1", "kind": "fact", "text": "prior node failed on the cache seam", "writer": "swarm-a05-be"}


def test_full_brief_joins_context_and_recall_without_degradation(serve):
    serve(entries=[ENTRY])
    brief = briefs.build_brief("N1", archetype="backend", repo="acme/widgets")
    assert brief["context_source"] == "substrate"
    assert "decided: postgres" in brief["context"]
    assert brief["recall"]["source"] == "memory"
    assert brief["recall"]["pack"][0]["text"] == ENTRY["text"]
    assert brief["degradations"] == []
    assert brief["present"] is True
    assert "## Brief context" in brief["section"]
    assert "## Recall" in brief["section"]
    assert ENTRY["text"] in brief["section"]
    assert brief["docs"]["source"] == "docs"
    assert brief["docs"]["freshness"]["state"] == "fresh"
    assert brief["docs"]["freshness"]["item_count"] == 3
    assert "## Docs" in brief["section"]


def test_substrate_off_brief_is_empty_and_labelled():
    brief = briefs.build_brief("N1", archetype="backend", repo="acme/widgets")
    assert brief["present"] is False
    assert brief["context"] == "" and brief["context_source"] == "absent"
    assert brief["recall"]["source"] == "absent" and brief["recall"]["pack"] == []
    assert brief["section"] == ""
    fallbacks = {(d["function"], d["window"], d["fallback"]) for d in brief["degradations"]}
    assert ("memory", "brief-context", "substrate-off") in fallbacks
    assert ("memory", "brief-recall", "absent-pack") in fallbacks


def test_context_absent_while_recall_flows_is_labelled(serve):
    serve(entries=[ENTRY], brief="")
    brief = briefs.build_brief("N1", archetype="backend", repo="acme/widgets")
    assert brief["context_source"] == "absent"
    assert brief["recall"]["source"] == "memory"
    assert brief["present"] is True
    assert [(d["window"], d["fallback"]) for d in brief["degradations"]] == [
        ("brief-context", "no-run-start-context")
    ]
    assert "## Brief context" not in brief["section"]
    assert "## Recall" in brief["section"]


def test_recall_degradations_are_carried_through_never_dropped(monkeypatch):
    # The recall layer's own labels (here: a deferred fetch) must survive assembly verbatim.
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    degraded_pack = {
        "pack": [], "source": "absent", "node_id": "N1",
        "degradations": [{"function": "embeddings", "window": "recall-fetch", "fallback": "defer-recall-planning"}],
    }
    monkeypatch.setattr(recall, "fetch_pack", lambda *a, **k: dict(degraded_pack))
    brief = briefs.build_brief("N1", archetype="backend")
    assert {"function": "embeddings", "window": "recall-fetch", "fallback": "defer-recall-planning"} \
        in brief["degradations"]


def test_stale_pack_is_labelled_in_brief_and_section(monkeypatch):
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    stale_pack = {
        "pack": [{"kind": "outcome", "text": "an old outcome"}], "source": "stale", "stale": True, "node_id": "N1",
        "degradations": [{"function": "memory", "window": "recall-fetch", "fallback": "stale-cache"}],
    }
    monkeypatch.setattr(recall, "fetch_pack", lambda *a, **k: dict(stale_pack))
    brief = briefs.build_brief("N1", archetype="backend")
    assert brief["recall"]["source"] == "stale"
    assert {"function": "memory", "window": "recall-fetch", "fallback": "stale-cache"} in brief["degradations"]
    assert "stale" in brief["section"]  # the recall layer's own stale marking reaches the agent
    assert brief["present"] is True


def test_brief_never_raises_when_the_transport_explodes(serve, monkeypatch):
    serve()
    monkeypatch.setattr(substrate_client, "_open",
                        lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("down")))
    brief = briefs.build_brief("N1", archetype="backend", repo="acme/widgets")
    assert brief["present"] is False
    assert brief["degradations"]  # labelled, not silent
