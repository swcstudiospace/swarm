"""X7 anchored runs: pending anchor request / re-run completion / 7.3 law.

Fail-open mirror of tests/test_ledger_proof.py: the anchor surface does not
exist yet, so every probe outcome except ``ok``-with-a-root is an honest
``pending`` record that re-runs cleanly. When the surface lands, a re-run of
the same pending record completes to ``anchored``.
"""

from __future__ import annotations

import pathlib

from swarm import anchor_proof, substrate_client
from swarm.anchor_proof import anchor_section, anchor_status, request_anchor

HOUR = "2026-12-06T00:00Z"


def _events(n: int = 2) -> list[dict]:
    return [
        {
            "ts": f"2026-12-06T00:00:0{i}Z",
            "type": "task.transition",
            "source": "swarm",
            "correlation_id": "corr-x7",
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


def _landed(monkeypatch, root: str = "devnet:root-abc", seen: list | None = None):
    def fake(tool, args):
        if seen is not None:
            seen.append(tool)
        return substrate_client.Outcome("ok", {"root": root, "hour": HOUR})

    monkeypatch.setattr(substrate_client, "mcp_call_outcome", fake)


def test_unlanded_surface_returns_pending_not_a_root(monkeypatch):
    _down(monkeypatch)
    assert anchor_proof.ANCHOR_TOOL == "anchor_position"
    rec = request_anchor("corr-x7", events=_events(3), hour=HOUR)
    assert rec["status"] == "pending"
    assert rec["root"] is None
    assert rec["correlation_id"] == "corr-x7"
    assert rec["hour"] == HOUR
    assert rec["event_count"] == 3
    assert rec["verify_entrypoint"] == "anchor_position"
    assert "anchor_position" in rec["dependency"]


def test_every_probe_miss_is_pending_never_raises(monkeypatch):
    for status in ("off", "unreachable", "error", "refused", "busy"):
        _down(monkeypatch, status)
        rec = request_anchor("corr-x7", hour=HOUR)
        assert rec["status"] == "pending", status
        assert rec["reason"] == status, status
        assert rec["root"] is None, status


def test_ok_without_root_stays_pending(monkeypatch):
    monkeypatch.setattr(
        substrate_client,
        "mcp_call_outcome",
        lambda tool, args: substrate_client.Outcome("ok", {"hour": HOUR}),
    )
    rec = request_anchor("corr-x7", events=_events(), hour=HOUR)
    assert rec["status"] == "pending"
    assert rec["root"] is None
    assert rec["reason"] == "malformed"


def test_pending_rerun_completes_when_surface_lands(monkeypatch):
    _down(monkeypatch)
    pending = request_anchor("corr-x7", events=_events(2), hour=HOUR)
    assert pending["status"] == "pending"

    seen: list = []
    _landed(monkeypatch, seen=seen)
    done = anchor_status(pending)
    assert done["status"] == "anchored"
    assert done["root"] == "devnet:root-abc"
    assert done["hour"] == HOUR
    assert done["event_count"] == 2
    assert done["verify_entrypoint"] == "anchor_position"
    assert seen == ["anchor_position"]


def test_pending_rerun_stays_pending_while_unlanded(monkeypatch):
    _down(monkeypatch)
    pending = request_anchor("corr-x7", events=_events(), hour=HOUR)
    again = anchor_status(pending)
    assert again["status"] == "pending"
    assert again["root"] is None
    # The re-runnable record survives the round trip: same bucket, same count.
    assert again["hour"] == HOUR
    assert again["event_count"] == 2


def test_anchor_section_schema_pending_and_anchored(monkeypatch):
    _down(monkeypatch)
    pending = request_anchor("corr-x7", events=_events(2), hour=HOUR)
    assert anchor_section(pending) == {
        "status": "pending",
        "root": None,
        "hour": HOUR,
        "event_count": 2,
        "verify_entrypoint": "anchor_position",
    }

    # Same record re-run after the surface lands: pending -> complete.
    _landed(monkeypatch)
    done = anchor_status(pending)
    assert anchor_section(done) == {
        "status": "anchored",
        "root": "devnet:root-abc",
        "hour": HOUR,
        "event_count": 2,
        "verify_entrypoint": "anchor_position",
    }


def test_module_holds_no_key_material_and_makes_no_chain_writes(monkeypatch):
    import re

    source = pathlib.Path(anchor_proof.__file__).read_text()
    lowered = source.lower()
    assert "no key material" in lowered
    for forbidden in (
        "sign",
        "secret",
        "private_key",
        "mnemonic",
        "keypair",
        "send_transaction",
        "sign_transaction",
        "broadcast",
        "transaction",
        "wallet",
    ):
        assert re.search(r"\b" + re.escape(forbidden) + r"\b", lowered) is None, forbidden
    assert "mcp_call_outcome" in source

    # Runtime proof: every probe the module makes is the read/query tool,
    # never a write/broadcast surface.
    seen: list = []
    _landed(monkeypatch, seen=seen)
    request_anchor("corr-x7", hour=HOUR)
    anchor_status(request_anchor("corr-x7", hour=HOUR))
    assert seen and all(tool == anchor_proof.ANCHOR_TOOL for tool in seen)
    assert anchor_proof.ANCHOR_TOOL == "anchor_position"
