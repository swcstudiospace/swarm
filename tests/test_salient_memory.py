"""E10 salient-memory commit path: salience bar, hash-only payloads, door contract. No live server."""
import io
import json
from urllib.parse import urlparse

import pytest

from conftest import ROOT  # noqa: F401
from swarm import salient_memory as sm
from swarm import memory as mem
from swarm.errors import ErrorCode, SwarmError

RAW = "SECRET-RAW-HAZARD-DETAIL: credential leaked at db.internal:5432 hunter2"

def hazard(**kw):
    o = {"category": "hazard", "severity": "critical", "content": RAW,
         "correlation_id": "corr-e10", "task_id": "T-e10", "graph_id": "G1", "agent": "swarm-a10-sec"}
    o.update(kw)
    return o

def verdict(**kw):
    o = {"category": "verdict", "verdict": "failed", "severity": "high", "content": RAW,
         "correlation_id": "corr-e10", "task_id": "T-e10", "repo": "acme/widgets"}
    o.update(kw)
    return o

# --- salience bar ---
def test_below_bar_not_offered_and_no_write():
    calls = []
    def fake_write(*a, **k):
        calls.append((a, k))
        raise AssertionError("must not write")
    out = {"category": "verdict", "verdict": "passed", "severity": "low", "content": "routine pass note",
           "correlation_id": "c", "task_id": "t"}
    assert sm.assess_salience(out).above_bar is False
    assert sm.build_candidate(out) is None
    r = sm.commit_outcome(out, write=fake_write)
    assert r.state == sm.BELOW_BAR and r.wrote is False and calls == []

def test_below_bar_explicit_low_salience():
    assert sm.build_candidate(hazard(salience=0.2)) is None

def test_above_bar_hazard_and_verdict():
    assert sm.build_candidate(hazard()) is not None
    assert sm.build_candidate(verdict()) is not None
    assert sm.assess_salience(hazard()).score >= sm.SALIENCE_BAR
    assert sm.assess_salience(verdict()).score >= sm.SALIENCE_BAR

def test_empty_content_never_offered():
    assert sm.build_candidate({"category": "hazard", "severity": "critical", "content": "  "}) is None
    assert sm.commit_outcome({"category": "hazard", "severity": "critical"}).state == sm.EMPTY

def test_unknown_category_scores_zero():
    a = sm.assess_salience({"category": "note", "content": "x"})
    assert a.score == 0.0 and a.above_bar is False

# --- hash-only payload ---
def test_payload_is_hash_only_no_raw_content():
    c = sm.build_candidate(hazard())
    payload = c.payload_text()
    assert c.digest in payload and len(c.digest) == 64
    for leak in (RAW, "hunter2", "db.internal", "credential leaked", "SECRET-RAW"):
        assert leak not in payload
    # digest actually binds the raw content: different content, different digest
    c2 = sm.build_candidate(hazard(content="a different hazard detail"))
    assert c2.digest != c.digest

def test_write_call_carries_only_hash_payload():
    seen = {}
    def fake_write(kind, scope, text, **kw):
        seen.update(kind=kind, scope=scope, text=text, kw=kw)
        return mem.WriteOutcome(mem.ACCEPTED, reason="ok", idempotency_key="k", verified_persisted=True, entry_id="mem_1")
    r = sm.commit(sm.build_candidate(hazard()), write=fake_write)
    assert r.state == sm.COMMITTED and r.entry_id == "mem_1"
    assert RAW not in seen["text"] and "hunter2" not in seen["text"]
    assert seen["kind"] in mem.KIND_MAP  # closed vocabulary, not widened
    assert seen["kw"]["correlation_id"] == "corr-e10" and seen["kw"]["task_id"] == "T-e10"  # provenance

# --- door contract: denied raises E-POLICY, never retries silently ---
class _Resp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body.encode())
        self.status = status
    def __enter__(self):
        return self
    def __exit__(self, *e):
        self.close()

class FakeDenied:
    def __init__(self): self.posts = 0
    def __call__(self, req, timeout=None):
        path = urlparse(req.full_url).path
        assert path == "/memory", path
        self.posts += 1
        body = json.dumps({"outcome": "denied", "reason": "rbac.denied", "remedy": "ask owner", "verified_persisted": False})
        return _Resp(body)

@pytest.fixture()
def substrate_env(monkeypatch):
    from swarm import substrate_client
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test")
    monkeypatch.setenv("SUBSTRATE_TOKEN", "test-token")
    return substrate_client

def test_denied_raises_e_policy_single_attempt(substrate_env, monkeypatch):
    fake = FakeDenied()
    monkeypatch.setattr(substrate_env, "_open", fake)
    with pytest.raises(SwarmError) as ei:
        sm.commit(sm.build_candidate(hazard()))
    assert ei.value.code == ErrorCode.E_POLICY
    assert fake.posts == 1  # no silent retry

def test_denied_via_injected_write_propagates():
    def denied_write(*a, **k):
        raise SwarmError(ErrorCode.E_POLICY, "denied")
    with pytest.raises(SwarmError) as ei:
        sm.commit(sm.build_candidate(verdict()), write=denied_write)
    assert ei.value.code == ErrorCode.E_POLICY

def test_quarantine_and_unavailable_are_named_not_ok():
    def q_write(*a, **k):
        return mem.WriteOutcome(mem.QUARANTINED, reason="q", idempotency_key="k")
    r = sm.commit(sm.build_candidate(hazard()), write=q_write)
    assert r.state == sm.QUARANTINED and r.wrote is True
    def u_write(*a, **k):
        return mem.WriteOutcome(mem.UNAVAILABLE, reason="substrate.disabled", idempotency_key="k")
    assert sm.commit(sm.build_candidate(hazard()), write=u_write).state == sm.UNAVAILABLE
