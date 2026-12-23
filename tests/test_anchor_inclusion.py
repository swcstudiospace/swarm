"""X7Prove: verify_inclusion extends the X6 chain proof to anchor inclusion.

events (a swarm.ledger_proof.verify verdict) -> anchor-hour root -> devnet
memo: ``verified`` end to end when the anchor_position surface/hour has
landed, ``pending`` (re-runnable, completing via anchor_status) while
unlanded. The handover anchor bundle carries the inclusion result; old
bundles without the section still parse. 7.3 law throughout: read/cite
only, the anchor_position probe is the single surface touched.
"""

from __future__ import annotations

import pytest

from swarm import ledger_proof, substrate_client
from swarm import substrate_handoff as hand_mod
from swarm.anchor_proof import (
    anchor_position,
    anchor_section,
    anchor_status,
    request_anchor,
    verify_inclusion,
)

HOUR = "2026-12-06T00:00Z"
CORR = "corr-x7prove"
ROOT = "devnet:root-inclusion-7f"


def _chain_events(n: int = 3) -> list[dict]:
    events: list[dict] = []
    prev = "genesis"
    for i in range(n):
        digest = f"hash-{i}"
        events.append(
            {
                "seq": i,
                "hash": digest,
                "prev": prev,
                "msg_id": f"m{i}",
                "ts": f"2026-12-06T00:00:0{i}Z",
                "type": "task.transition",
                "source": "swarm",
                "correlation_id": CORR,
            }
        )
        prev = digest
    return events


def _local_events(n: int = 2) -> list[dict]:
    return [
        {
            "ts": f"2026-12-06T00:00:0{i}Z",
            "type": "task.transition",
            "source": "swarm",
            "correlation_id": CORR,
            "task_id": "T-1",
            "payload": {},
            "msg_id": f"m{i}",
        }
        for i in range(n)
    ]


def _down(monkeypatch, status: str = "unreachable"):
    monkeypatch.setattr(
        substrate_client,
        "mcp_call_outcome",
        lambda tool, args: substrate_client.Outcome(status),
    )


def _landed(monkeypatch, root: str = ROOT, seen: list | None = None):
    def fake(tool, args):
        if seen is not None:
            seen.append(tool)
        return substrate_client.Outcome("ok", {"root": root, "hour": HOUR})

    monkeypatch.setattr(substrate_client, "mcp_call_outcome", fake)


def test_anchored_fixture_verifies_inclusion_end_to_end(monkeypatch):
    _landed(monkeypatch)
    proof = ledger_proof.verify(_chain_events(3))
    assert proof["verdict"] == "intact"
    out = verify_inclusion(proof, correlation_id=CORR, hour=HOUR)
    assert out["status"] == "verified"
    assert out["chain_verdict"] == "intact"
    assert out["correlation_id"] == CORR
    assert out["hour"] == HOUR
    assert out["root"] == ROOT
    assert out["event_count"] == 3
    assert out["verify_entrypoint"] == "anchor_position"
    assert out["memo"] == "anchor"
    assert out["cites"][:3] == ["seq:0", "seq:1", "seq:2"]
    assert f"root:{ROOT}" in out["cites"]
    assert "memo:anchor" in out["cites"]


def test_pending_fixture_reports_pending_and_completes_on_rerun(monkeypatch):
    _down(monkeypatch)
    proof = ledger_proof.verify(_chain_events(3))
    pending = verify_inclusion(proof, correlation_id=CORR, hour=HOUR)
    assert pending["status"] == "pending"
    assert pending["root"] is None
    assert pending["chain_verdict"] == "intact"
    assert pending["correlation_id"] == CORR
    assert pending["hour"] == HOUR
    assert pending["event_count"] == 3
    assert pending["verify_entrypoint"] == "anchor_position"
    assert "anchor_position" in pending["dependency"]

    # The hour lands: anchor_status completes the pending record ...
    _landed(monkeypatch)
    completed = anchor_status(pending)
    assert completed["status"] == "anchored"
    assert completed["root"] == ROOT
    # ... and the inclusion proof verifies end to end on re-run.
    done = verify_inclusion(proof, anchor=completed)
    assert done["status"] == "verified"
    assert done["root"] == ROOT
    assert done["chain_verdict"] == "intact"
    assert done["event_count"] == 3

    # A pending record handed straight back in re-runs inline, no extra step.
    _down(monkeypatch)
    still = verify_inclusion(proof, correlation_id=CORR, hour=HOUR)
    assert still["status"] == "pending"
    _landed(monkeypatch)
    rerun = verify_inclusion(proof, anchor=still)
    assert rerun["status"] == "verified"
    assert rerun["root"] == ROOT


def test_chain_verdict_is_carried_never_upgraded(monkeypatch):
    _landed(monkeypatch)
    proof = ledger_proof.verify(_local_events(2))
    assert proof["verdict"] == "local-only"
    out = verify_inclusion(proof, correlation_id=CORR, hour=HOUR)
    assert out["status"] == "verified"
    assert out["chain_verdict"] == "local-only"  # inclusion never claims chain intact


def test_unverifiable_proof_stays_pending_even_when_landed(monkeypatch):
    _landed(monkeypatch)
    proof = {
        "verdict": "unverifiable",
        "source": "ledger",
        "chain": False,
        "reason": "unreachable",
        "event_count": 0,
    }
    out = verify_inclusion(proof, correlation_id=CORR, hour=HOUR)
    assert out["status"] == "pending"
    assert out["chain_verdict"] == "unverifiable"
    assert out["root"] is None


def test_proof_without_verdict_is_rejected():
    with pytest.raises(ValueError):
        verify_inclusion({"status": "pending"})


def test_proof_without_identity_is_rejected():
    with pytest.raises(ValueError):
        verify_inclusion({"verdict": "intact", "event_count": 1})


def test_only_the_anchor_surface_is_probed(monkeypatch):
    seen: list = []
    _landed(monkeypatch, seen=seen)
    proof = ledger_proof.verify(_chain_events())
    verify_inclusion(proof, correlation_id=CORR, hour=HOUR)
    assert seen and all(tool == "anchor_position" for tool in seen)


def test_computed_anchor_position_verifies_inclusion_without_probe():
    # U28: the landed pure anchor_position computation satisfies the X7
    # criteria (handover root + events -> root -> memo verified) with no
    # probe of any external surface.
    events = _chain_events(3)
    proof = ledger_proof.verify(events)
    anchor = anchor_position(CORR, hour=HOUR, events=events)
    assert anchor["status"] == "anchored" and anchor["root"]
    out = verify_inclusion(proof, anchor=anchor)
    assert out["status"] == "verified"
    assert out["chain_verdict"] == "intact"
    assert out["root"] == anchor["root"]
    assert out["hour"] == HOUR and out["event_count"] == 3
    assert out["verify_entrypoint"] == "anchor_position"
    assert out["memo"] == "anchor"
    assert f"root:{anchor['root']}" in out["cites"]
    assert "memo:anchor" in out["cites"]
    bundle = {"node_id": "T-u28", "goal": "computed anchor",
              "anchor": anchor_section(anchor)}
    parsed = hand_mod.parse_anchor_section(bundle)
    assert parsed["status"] == "anchored" and parsed["root"] == anchor["root"]


def test_computed_anchor_position_tamper_breaks_the_root_binding():
    # U28: a forged event changes the computed root, so inclusion over the
    # original proof cannot cite the tampered anchor as the same root.
    events = _chain_events(3)
    proof = ledger_proof.verify(events)
    good = anchor_position(CORR, hour=HOUR, events=events)
    forged_events = _chain_events(3)
    forged_events[1] = {**forged_events[1], "hash": "forged"}
    forged = anchor_position(CORR, hour=HOUR, events=forged_events)
    assert forged["root"] != good["root"]
    out = verify_inclusion(ledger_proof.verify(forged_events), anchor=good)
    assert out["root"] == good["root"]  # cites the anchor it was handed, honestly


def test_handover_anchor_bundle_carries_inclusion_and_old_bundles_parse(monkeypatch):
    _landed(monkeypatch)
    events = _chain_events(2)
    proof = ledger_proof.verify(events)
    anchor = request_anchor(CORR, events=events, hour=HOUR)
    out = verify_inclusion(proof, anchor=anchor)
    assert out["status"] == "verified"
    bundle = {
        "node_id": "T-prove",
        "goal": "carry the inclusion result",
        "anchor": anchor_section(anchor),
        "inclusion": out,
    }
    assert bundle["anchor"]["root"] == ROOT
    assert bundle["inclusion"]["status"] == "verified"
    assert bundle["inclusion"]["root"] == bundle["anchor"]["root"]
    assert bundle["inclusion"]["hour"] == bundle["anchor"]["hour"]
    assert bundle["inclusion"]["chain_verdict"] == "intact"
    assert hand_mod.parse_anchor_section(bundle)["status"] == "anchored"
    old = hand_mod.parse_anchor_section({"node_id": "T-old", "goal": "predates the section"})
    assert old["status"] == "pending"
    assert old["root"] is None
    assert old["reason"]
