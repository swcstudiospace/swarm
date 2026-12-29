"""E8 (SPE-47422): Nexus-routed recall blend, per-source provenance.

Recorded-response pack tests: the pack is built from recorded Nexus /
Hindsight / docs responses (tests/fixtures/nexus_recall_recorded.json)
with no live Nexus dependency. Laws: every item carries per-source
provenance; the local stand-in appears only as a labelled fallback.
"""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

from swarm import nexus_recall, substrate_client
from swarm import substrate_tee as tee_mod


class _Resp:
    def __init__(self, text, status=200):
        self._buf = io.BytesIO(text.encode("utf-8"))
        self.status = status
    def read(self, amt=-1): return self._buf.read(amt)
    def close(self): self._buf.close()
    def __enter__(self): return self
    def __exit__(self, *exc): self.close()


class FakeSurfaces:
    def __init__(self, replies):
        self.replies = replies
        self.tools = []
    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        tool = body["params"]["name"]
        self.tools.append(tool)
        rpc = {"jsonrpc": "2.0", "id": body["id"],
               "result": {"content": [{"type": "text", "text": json.dumps(self.replies.get(tool))}]}}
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
    yield
    substrate_client.reset()
    tee_mod.reset()


def test_recorded_pack_blends_all_sources_with_provenance():
    pack = nexus_recall.load_recorded_pack()
    out = nexus_recall.blend_responses(pack["responses"])
    assert out["source"] == "nexus-blend"
    assert out["provenance_counts"] == {"hindsight": 2, "nexus": 2, "docs": 1}
    for item in out["pack"]:
        assert item["provenance"]["source"] == item["source"]
        assert item["source"] in nexus_recall.SOURCES
    assert out["pack"][0]["source"] == "hindsight"  # highest recorded score first
    nexus_items = [i for i in out["pack"] if i["source"] == "nexus"]
    assert nexus_items[0]["provenance"]["plane"] == "nexus-graph"


def test_recorded_pack_nexus_down_still_blends_labelled():
    pack = nexus_recall.load_recorded_pack()
    out = nexus_recall.blend_responses({k: v for k, v in pack["nexus_down"].items() if v is not None})
    assert out["sources"] == ["hindsight"] and out["provenance_counts"] == {"hindsight": 1}


def test_no_surface_answers_is_labelled_local_fallback():
    out = nexus_recall.blend_responses({})
    assert out["source"] == "local_fallback" and out["pack"] == []
    assert out["degradations"][0]["fallback"] == "local_fallback"


def test_fetch_blended_pack_over_recorded_surface(monkeypatch):
    pack = nexus_recall.load_recorded_pack()
    replies = {"memory_search": pack["responses"]["hindsight"], "nexus_search": pack["responses"]["nexus"], "docs_search": pack["responses"]["docs"]}
    fake = FakeSurfaces(replies)
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    monkeypatch.setenv("SUBSTRATE_TOKEN", "test-token")
    monkeypatch.setattr(substrate_client, "_open", fake)
    out = nexus_recall.fetch_blended_pack("nexus recall")
    assert fake.tools == ["memory_search", "nexus_search", "docs_search"]
    assert out["source"] == "nexus-blend" and out["provenance_counts"]["nexus"] == 2
    section = nexus_recall.render_blended_section(out)
    assert "source: nexus" in section and "source: hindsight" in section


def test_fetch_substrate_off_is_local_fallback():
    out = nexus_recall.fetch_blended_pack("anything")
    assert out["source"] == "local_fallback" and out["pack"] == []


def test_normalise_limit_below_one_still_admits_first_usable_item():
    reply = [{"text": ""}, {"text": "first"}, {"text": "second"}]
    assert [i["text"] for i in nexus_recall._normalise("nexus", reply, 0)] == ["first"]
    assert [i["text"] for i in nexus_recall._normalise("nexus", reply, -3)] == ["first"]
