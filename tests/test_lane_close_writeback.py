"""X2 hindsight write-back at lane/unit close.

The unit-close hook (scripts/swarm_run.py::offer_hindsight_at_close) builds + offers the lane
lesson fail-open: a verdict close offers (admitted/cited/quarantined recorded), memory
down/unavailable records a marked UNAVAILABLE skip, and the close itself is never affected.
No live substrate; availability and the memory surface are faked per test.
"""

import importlib
from pathlib import Path

import pytest

from swarm.memory import WriteOutcome

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def sr(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)
    from swarm import store_capabilities

    store_capabilities.reset()  # isolation: the X1 map is process-global
    spec = importlib.util.spec_from_file_location("swarm_run_close_under_test", ROOT / "scripts" / "swarm_run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeStore:
    """The notes surface the close hook records the offer state on."""

    def __init__(self, fail_notes=False):
        self.notes = {}
        self.fail_notes = fail_notes

    def set_notes(self, tid, **kv):
        if self.fail_notes:
            raise RuntimeError("notes store down")
        self.notes.setdefault(tid, {}).update(kv)
        return {"task_id": tid}


def _task(**kw):
    base = {"task_id": "T-1", "correlation_id": "corr-1", "capability": "code.backend", "agent_id": "A05", "attempt": 1, "notes_json": {}}
    base.update(kw)
    return base


def _emit_box():
    box = []
    return box, lambda event, payload: box.append((event, payload))


def test_close_offers_on_verdict(sr, monkeypatch):
    """A verdict close offers the lesson: an accepted write is ADMITTED and recorded."""
    store = FakeStore()
    monkeypatch.setattr(sr.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(sr.swarm_memory, "memory_query", lambda *a, **k: [])
    calls = {}

    def fake_write(kind, scope, text, **kw):
        calls.update({"kind": kind, "scope": scope, "text": text, **kw})
        return WriteOutcome(status="accepted", reason="stored", idempotency_key="k-1", verified_persisted=True, entry_id="e-1", attempts=1)

    monkeypatch.setattr(sr.swarm_memory, "memory_write", fake_write)
    box, emit = _emit_box()
    result = {"task_id": "T-1", "state": "IN_REVIEW", "summary_md": "implemented orders endpoint"}
    state = sr.offer_hindsight_at_close(store, _task(), "IN_REVIEW", result=result, emit=emit)
    assert state == "ADMITTED"
    assert calls["kind"] == "pattern"
    assert calls["scope"] == "graph"
    assert calls["task_id"] == "T-1" and calls["correlation_id"] == "corr-1"
    note = store.notes["T-1"]["hindsight"]
    assert note["state"] == "ADMITTED" and note["entry_id"] == "e-1"
    assert note["x1"] == "memory-function:available"
    assert box and box[0][0] == "hindsight.offered" and box[0][1]["state"] == "ADMITTED"


def test_close_memory_down_unaffected_with_marked_skip(sr, monkeypatch):
    """Memory down: the close is unaffected, nothing is written, the skip is X1-marked."""
    from swarm import store_capabilities

    store_capabilities.reset()  # isolation: a prior test may have marked memory down/up
    store = FakeStore()
    monkeypatch.setattr(sr.substrate_client, "enabled", lambda env=None: False)

    def no_write(*a, **k):
        raise AssertionError("memory_write must not run when memory is down")

    monkeypatch.setattr(sr.swarm_memory, "memory_write", no_write)
    box, emit = _emit_box()
    result = {"task_id": "T-1", "state": "FAILED", "error": {"code": "E-CONTRACT", "message": "boom"}}
    state = sr.offer_hindsight_at_close(store, _task(), "FAILED", result=result, emit=emit)
    assert state == "UNAVAILABLE"
    note = store.notes["T-1"]["hindsight"]
    assert note["state"] == "UNAVAILABLE" and note["reason"] == "substrate.disabled"
    assert note["x1"] == "memory-function:unavailable"
    assert box and box[0][1]["state"] == "UNAVAILABLE"


def test_close_records_quarantined(sr, monkeypatch):
    """A quarantined write records QUARANTINED with the governance reason."""
    store = FakeStore()
    monkeypatch.setattr(sr.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(sr.swarm_memory, "memory_query", lambda *a, **k: [])
    monkeypatch.setattr(
        sr.swarm_memory,
        "memory_write",
        lambda *a, **k: WriteOutcome(status="quarantined", reason="held", idempotency_key="k-2", quarantine_id="q-1", attempts=1),
    )
    result = {"task_id": "T-1", "state": "FAILED", "error": {"code": "E-DEP", "message": "store down"}}
    assert sr.offer_hindsight_at_close(store, _task(), "FAILED", result=result) == "QUARANTINED"
    note = store.notes["T-1"]["hindsight"]
    assert note["state"] == "QUARANTINED" and note["reason"] == "held"


def test_close_duplicate_cited_without_write(sr, monkeypatch):
    """A subject already in memory is CITED with its entry id; no write runs."""
    store = FakeStore()
    monkeypatch.setattr(sr.substrate_client, "enabled", lambda env=None: True)
    result = {"task_id": "T-1", "state": "FAILED", "error": {"code": "E-CONTRACT", "message": "boom"}}
    # The close shapes a retro keyed by the error code; the stored entry carries it.
    monkeypatch.setattr(sr.swarm_memory, "memory_query", lambda *a, **k: [{"id": "e-9", "subject": "E-CONTRACT", "text": "earlier lesson"}])

    def no_write(*a, **k):
        raise AssertionError("a duplicate must be cited, not rewritten")

    monkeypatch.setattr(sr.swarm_memory, "memory_write", no_write)
    assert sr.offer_hindsight_at_close(store, _task(), "FAILED", result=result) == "CITED"
    note = store.notes["T-1"]["hindsight"]
    assert note["state"] == "CITED" and note["entry_id"] == "e-9"


def test_close_empty_outcome_and_dry_run_write_nothing(sr, monkeypatch):
    """Empty outcomes and dry runs write nothing; both record a SKIPPED state."""
    monkeypatch.setattr(sr.substrate_client, "enabled", lambda env=None: True)

    def no_write(*a, **k):
        raise AssertionError("empty outcomes and dry runs write nothing")

    monkeypatch.setattr(sr.swarm_memory, "memory_write", no_write)
    store = FakeStore()
    assert sr.offer_hindsight_at_close(store, _task(), "", result=None) == "SKIPPED"
    assert store.notes["T-1"]["hindsight"]["reason"] == "empty-outcome"
    dry = _task(notes_json={"dry_run": True})
    assert sr.offer_hindsight_at_close(store, dry, "IN_REVIEW", result={"state": "IN_REVIEW"}) == "SKIPPED"
    assert store.notes["T-1"]["hindsight"]["reason"] == "dry-run"


def test_close_never_raises(sr, monkeypatch):
    """A broken notes store, a throwing writer and a throwing emitter still return a state."""
    monkeypatch.setattr(sr.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(sr.swarm_memory, "memory_query", lambda *a, **k: [])

    def bad_write(*a, **k):
        raise RuntimeError("substrate blew up mid-write")

    monkeypatch.setattr(sr.swarm_memory, "memory_write", bad_write)

    def bad_emit(event, payload):
        raise RuntimeError("bus down")

    store = FakeStore(fail_notes=True)
    result = {"task_id": "T-1", "state": "FAILED", "error": {"code": "E-X", "message": "x"}}
    assert sr.offer_hindsight_at_close(store, _task(), "FAILED", result=result, emit=bad_emit) == "UNAVAILABLE"
