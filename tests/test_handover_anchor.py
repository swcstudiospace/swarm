"""X7Wire: the handover's `anchor` section (swarm/substrate_handoff.py, additive).

The section carries {status: pending|anchored, root, hour, event_count, verify_entrypoint}, sourced
from swarm.anchor_proof's record shape and fail-open to pending with a reason while that
module/surface is absent. Old bundles without the section still parse (backward compat). No other
bundle behavior is touched here.
"""
import types

import swarm
from swarm import substrate_handoff as hand_mod


def _anchored_record():
    return {"status": "anchored", "root": "devnet-root-9f3a", "hour": "2026-12-06T01:00:00Z",
            "event_count": 41, "verify_entrypoint": "anchor_position"}


def test_anchored_fixture_bundle_carries_the_section():
    bundle = {"node_id": "T-1", "goal": "wire the anchor section",
              "anchor": hand_mod.anchor_section(_anchored_record())}
    parsed = hand_mod.parse_anchor_section(bundle)
    assert parsed["status"] == "anchored"
    assert parsed["root"] == "devnet-root-9f3a"
    assert parsed["hour"] == "2026-12-06T01:00:00Z"
    assert parsed["event_count"] == 41
    assert parsed["verify_entrypoint"] == "anchor_position"
    assert "reason" not in parsed  # anchored needs no excuse


def test_pending_fixture_carries_pending_honestly():
    # swarm.anchor_proof has not landed: no record offered, no root fabricated.
    section = hand_mod.anchor_section()
    assert section["status"] == "pending"
    assert section["root"] is None and section["hour"] is None
    assert section["event_count"] == 0
    assert section["verify_entrypoint"]  # the probed surface is still named
    assert section["reason"]  # pending always says why
    assert hand_mod.parse_anchor_section({"node_id": "T-2", "anchor": section})["status"] == "pending"


def test_old_bundle_without_the_section_still_parses():
    parsed = hand_mod.parse_anchor_section({"node_id": "T-3", "goal": "predates the section"})
    assert parsed["status"] == "pending"
    assert parsed["root"] is None
    assert parsed["reason"]  # the gap is named, not raised


def test_anchored_claim_without_a_root_stays_pending():
    parsed = hand_mod.parse_anchor_section({"anchor": {"status": "anchored", "event_count": 7}})
    assert parsed["status"] == "pending"
    assert parsed["root"] is None and parsed["reason"]


def test_present_anchor_proof_record_shapes_the_section(monkeypatch):
    stub = types.ModuleType("swarm.anchor_proof")
    stub.ANCHOR_TOOL = "anchor_position"
    monkeypatch.setattr(swarm, "anchor_proof", stub, raising=False)
    section = hand_mod.anchor_section({"status": "anchored", "root": "r", "hour": "h",
                                       "event_count": 3})
    assert section["status"] == "anchored"
    assert section["verify_entrypoint"] == "anchor_position"  # sourced from the module
