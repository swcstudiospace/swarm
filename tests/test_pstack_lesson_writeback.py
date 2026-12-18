"""E7 (P-SPE-20 Phase 5): governed lane-lesson write-back at production time.

The pstack profile produces lane lessons in ``run_bundle``; E7 wires the
governed door (``swarm.lane_lessons.offer``) into that production point:
the offer is invoked first, the profile-local store is used only on
governed-door failure and is labelled as the fallback, and a lesson
offered in one "session" (store instance + governed backend) is
recallable from another via governed memory search.

No live substrate here; the governed door is faked per test at the
``offer`` seam (the same seam ``tests/test_lane_lessons.py`` fakes one
layer down). The live cross-session check is E7's own live step,
recorded in the phase record, not in this file.
"""

from dataclasses import dataclass

import pytest

from swarm import lane_lessons as ll
from swarm.profiles import pstack


@dataclass
class FakeOffer:
    state: str
    entry_id: str | None = "e-1"
    reason: str = "fake door"
    idempotency_key: str = "k-1"

    def __call__(self, candidate):
        self.candidate = candidate
        return ll.OfferResult(
            state=self.state,
            subject=candidate.subject,
            entry_id=self.entry_id if self.state in pstack.GOVERNED_STATES else None,
            wrote=self.state in pstack.GOVERNED_STATES,
            reason=self.reason,
            idempotency_key=self.idempotency_key,
        )


def _run(store, diff="diff A", **kw):
    return pstack.run_bundle(
        diff,
        runner=lambda lane, h: True,
        cache=pstack.VerdictCache(),
        lessons=store,
        correlation_id="corr-1",
        task_id="T-1",
        **kw,
    )


def test_offer_invoked_at_production_point_and_governed_lesson_not_kept_locally():
    offer = FakeOffer(ll.ADMITTED)
    store = pstack.LocalLessonStore(offer_fn=offer)
    result = _run(store)
    assert offer.candidate is not None  # the offer was invoked with the built candidate
    assert result.lesson is not None
    assert result.lesson["storage"] == "governed"
    assert result.lesson_storage == "governed"
    assert result.lesson["governed_state"] == ll.ADMITTED
    assert result.lesson["entry_id"] == "e-1"
    assert result.lesson["origin"] == "lane-writeback"
    assert len(store) == 0  # local store NOT used on governed success
    assert len(store.governed) == 1  # only a citation is kept
    assert store.recall() == ()


def test_cited_lesson_is_governed_not_local():
    store = pstack.LocalLessonStore(offer_fn=FakeOffer(ll.CITED))
    result = _run(store)
    assert result.lesson["storage"] == "governed"
    assert result.lesson["governed_state"] == ll.CITED
    assert len(store) == 0


@pytest.mark.parametrize("state", [ll.UNAVAILABLE, ll.QUARANTINED, ll.PROPOSAL, ll.CONFLICT])
def test_governed_failure_uses_local_store_labelled(state):
    store = pstack.LocalLessonStore(offer_fn=FakeOffer(state))
    result = _run(store)
    assert result.lesson["storage"] == "local-fallback"
    assert result.lesson_storage == "local-fallback"
    assert result.lesson["governed_state"] == state
    assert result.lesson["origin"] == "lane-writeback"
    assert len(store) == 1
    # ...and the fallback lesson is what the next bundle recalls locally.
    result2 = _run(store, diff="diff B")
    assert result2.recall_pack and result2.recall_pack[0]["subject"] == result.lesson["subject"]
    assert result2.recall_pack[0]["storage"] == "local-fallback"


def test_offer_raising_degrades_to_labelled_local_fallback():
    def boom(candidate):
        raise RuntimeError("door exploded")

    store = pstack.LocalLessonStore(offer_fn=boom)
    result = _run(store)
    assert result.lesson["storage"] == "local-fallback"
    assert result.lesson["governed_state"] == ll.UNAVAILABLE
    assert "door exploded" in result.lesson["governed_reason"]
    assert len(store) == 1


def test_default_door_with_substrate_off_is_labelled_local_fallback(monkeypatch):
    """No injection + substrate disabled: the real offer reports
    UNAVAILABLE without a write, and the lesson lands in the local
    fallback, labelled — never silently local-only as before E7."""
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)
    from swarm import store_capabilities

    store_capabilities.reset()
    store = pstack.LocalLessonStore()
    result = _run(store)
    assert result.lesson["storage"] == "local-fallback"
    assert result.lesson["governed_state"] == ll.UNAVAILABLE
    assert len(store) == 1


class FakeGovernedBackend:
    """One shared governed memory behind two independent sessions."""

    def __init__(self):
        self.entries = []

    def offer(self, candidate):
        self.entries.append(
            {
                "id": f"e-{len(self.entries) + 1}",
                "subject": candidate.subject,
                "text": candidate.text,
                "origin": "lane-writeback",
            }
        )
        return ll.OfferResult(
            state=ll.ADMITTED,
            subject=candidate.subject,
            entry_id=self.entries[-1]["id"],
            wrote=True,
            reason="stored",
            idempotency_key="k-x",
        )

    def search(self, query, limit=100):
        q = " ".join(str(query).split()).lower()
        return [e for e in self.entries if q in e["subject"]]


def test_lesson_offered_in_session_a_recallable_in_session_b():
    backend = FakeGovernedBackend()
    session_a = pstack.LocalLessonStore(offer_fn=backend.offer)
    written = _run(session_a)
    assert written.lesson["storage"] == "governed"
    # Session B: a fresh store (nothing local carried over) recalls the
    # lesson through governed memory search, provenance marker intact.
    session_b = pstack.LocalLessonStore(offer_fn=backend.offer)
    assert session_b.recall() == ()
    found = backend.search(written.lesson["subject"])
    assert len(found) == 1
    assert found[0]["origin"] == "lane-writeback"
    assert found[0]["id"] == written.lesson["entry_id"]
    assert found[0]["text"] == written.lesson["text"]
