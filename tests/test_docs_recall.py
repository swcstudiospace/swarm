"""E9 (SPE-47422): docs-plane recall with measured freshness.

The laws under test: freshness is a measurement recorded in the
answer (corpus as-of + age + item count), never assumed; a stale,
degraded or absent docs plane degrades the brief labelled; docs
recall is advisory and fail-open, and reaches the docs plane only
through Substrate's MCP surface (docs_search / corpus_status) — no
LightRAG client exists in Swarm.
"""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest

from swarm import briefs, docs_recall, recall, substrate_client
from swarm import substrate_tee as tee_mod

NOW = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)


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


def _status(as_of, active=502, lag=60):
    return {"total": active, "active": active, "tombstoned": 0, "quarantined": 0,
            "lastIngestAt": as_of, "lagSeconds": lag, "manifestVersion": 1046}


def _docs_reply(snippet="recall packs are advisory", **over):
    reply = {"chunks": [{"title": "Recall guide", "source_url": "docs/recall.md", "heading_path": "",
                         "commit": "abc", "snippet": snippet, "score": 1,
                         "document_id": "d1", "chunk_id": "c1"}],
             "corpus_root": "root1", "corpus_count": 502}
    reply.update(over)
    return reply


class FakeDocs:
    """Stands in for substrate_client._open, answering MCP tools by name."""

    def __init__(self, status=None, docs=None, brief="# Run context\n", entries=()):
        self.status_reply = status
        self.docs_reply = docs
        self.brief = brief
        self.entries = list(entries)
        self.tools = []

    def __call__(self, req, timeout=None):
        path = urlparse(req.full_url).path
        body = json.loads(req.data)
        if path == "/brief":
            return _Resp(self.brief)
        assert path == "/mcp", path
        tool = body["params"]["name"]
        self.tools.append(tool)
        payload = {"memory_search": self.entries, "docs_search": self.docs_reply,
                   "corpus_status": self.status_reply}[tool]
        rpc = {"jsonrpc": "2.0", "id": body["id"],
               "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
        return _Resp(json.dumps(rpc))


_PINNED = {k: v for k, v in sys.modules.items() if k == "swarm" or k.startswith("swarm.")}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k, v in _PINNED.items():
        monkeypatch.setitem(sys.modules, k, v)
    for k in [k for k in os.environ if k.startswith(("SUBSTRATE_", "SWARM_"))]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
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
        fake = FakeDocs(**kw)
        monkeypatch.setattr(substrate_client, "_open", fake)
        return fake

    return _serve


FRESH_AS_OF = (NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
STALE_AS_OF = (NOW - timedelta(days=8)).isoformat().replace("+00:00", "Z")


def test_measure_freshness_fresh_stale_unmeasured():
    fresh = docs_recall.measure_freshness(_status(FRESH_AS_OF), now=NOW)
    assert fresh["state"] == "fresh" and fresh["item_count"] == 502 and fresh["as_of"] == FRESH_AS_OF
    assert fresh["age_s"] == pytest.approx(300, abs=1)
    stale = docs_recall.measure_freshness(_status(STALE_AS_OF), now=NOW)
    assert stale["state"] == "stale" and stale["age_s"] > docs_recall.DEFAULT_MAX_AGE_S
    for bad in (None, {}, {"lastIngestAt": None}, {"lastIngestAt": "not-a-date"}):
        got = docs_recall.measure_freshness(bad, now=NOW)
        assert got["state"] == "unmeasured" and got["age_s"] is None


def test_fresh_docs_recorded_in_answer(serve):
    fake = serve(status=_status(FRESH_AS_OF), docs=_docs_reply())
    got = docs_recall.fetch_docs("recall", now=NOW)
    assert fake.tools == ["corpus_status", "docs_search"]
    assert got["source"] == "docs"
    assert got["items"][0]["text"] == "recall packs are advisory"
    assert got["items"][0]["plane"] == "docs"
    assert got["freshness"]["state"] == "fresh"
    assert got["freshness"]["item_count"] == 502
    assert got["freshness"]["corpus_count"] == 502
    assert got["freshness"]["corpus_root"] == "root1"
    assert got["degradations"] == []


def test_stale_plane_degrades_labelled(serve):
    serve(status=_status(STALE_AS_OF, lag=684258), docs=_docs_reply())
    got = docs_recall.fetch_docs("recall", now=NOW)
    assert got["source"] == "degraded"
    assert got["freshness"]["state"] == "stale"
    assert {"function": "docs", "window": "brief-docs", "fallback": "stale-docs-plane"} in got["degradations"]
    section = docs_recall.render_docs_section(got)
    assert "stale" in section and STALE_AS_OF in section and "502 active documents" in section


def test_degraded_plane_reply_degrades_labelled(serve):
    serve(status=_status(FRESH_AS_OF),
          docs=_docs_reply(degraded=True, reason="rag breaker open", backend="hindsight", fallback="hindsight"))
    got = docs_recall.fetch_docs("recall", now=NOW)
    assert got["source"] == "degraded"
    assert any(d["fallback"] == "docs-plane-degraded" and d.get("reason") == "rag breaker open"
               for d in got["degradations"])
    assert "degraded" in docs_recall.render_docs_section(got)


def test_absent_plane_and_substrate_off(serve):
    serve(status=_status(FRESH_AS_OF), docs={"chunks": []})
    got = docs_recall.fetch_docs("recall", now=NOW)
    assert got["source"] == "absent" and got["items"] == []
    assert any(d["fallback"] == "absent-docs" for d in got["degradations"])
    assert docs_recall.render_docs_section(got) == ""


def test_substrate_off_is_absent_and_unmeasured():
    got = docs_recall.fetch_docs("recall", now=NOW)
    assert got["source"] == "absent"
    assert got["freshness"]["state"] == "unmeasured"
    assert got["degradations"] == [{"function": "docs", "window": "brief-docs", "fallback": "substrate-off"}]


def test_unmeasured_freshness_is_labelled_never_fresh(serve):
    serve(status=None, docs=_docs_reply())
    got = docs_recall.fetch_docs("recall", now=NOW)
    assert got["freshness"]["state"] == "unmeasured"
    assert got["source"] == "degraded"
    assert any(d["fallback"] == "freshness-unmeasured" for d in got["degradations"])


def test_brief_carries_docs_freshness_and_stale_label(serve):
    serve(status=_status(STALE_AS_OF, lag=684258), docs=_docs_reply(),
          entries=[{"id": "mem_1", "kind": "fact", "text": "prior outcome", "writer": "swarm-a05-be"}])
    brief = briefs.build_brief("N1", archetype="backend")
    assert brief["docs"]["freshness"]["state"] == "stale"
    assert brief["docs"]["freshness"]["item_count"] == 502
    assert {"function": "docs", "window": "brief-docs", "fallback": "stale-docs-plane"} in brief["degradations"]
    assert "## Docs" in brief["section"] and "stale" in brief["section"]
    assert brief["present"] is True


def test_brief_with_docs_absent_still_proceeds(serve):
    serve(status=_status(FRESH_AS_OF), docs={"chunks": []})
    brief = briefs.build_brief("N1", archetype="backend")
    assert brief["docs"]["source"] == "absent"
    assert any(d["function"] == "docs" for d in brief["degradations"])
    assert "## Docs" not in brief["section"]
