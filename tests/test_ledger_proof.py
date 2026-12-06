"""X6 ledger audit spine: collector / verifier / dispute-resolution proofs.

Mirrors PLAN section Design/Acceptance: a tampered chain fixture fails at the
exact seq; a rotated-away local log plus a ledger-source fixture proves from
the ledger alone; a disagreement resolves to the ledger; an unreachable
ledger is ``unverifiable``, never ``intact``.
"""

from __future__ import annotations

from swarm import ledger_proof, substrate_client
from swarm.ledger_proof import collect, resolve_dispute, verify


def _chain(n: int, *, tamper_prev_at: int | None = None) -> list[dict]:
    events = []
    for seq in range(n):
        events.append(
            {
                "seq": seq,
                "hash": f"h{seq}",
                "prev": "genesis" if seq == 0 else f"h{seq - 1}",
                "type": "ledger.entry",
                "msg_id": f"ledger-{seq}",
            }
        )
    if tamper_prev_at is not None:
        events[tamper_prev_at]["prev"] = "h-forged"
    return events


def _local_events() -> list[dict]:
    # Landed runlog shape: ts/type/source/correlation/task/payload/msg_id --
    # note the ABSENCE of hash/prev fields.
    return [
        {
            "ts": "2026-12-06T00:00:01Z",
            "type": "task.transition",
            "source": "swarm",
            "correlation_id": "corr-x6",
            "task_id": "T-1",
            "payload": {},
            "msg_id": "m1",
        },
        {
            "ts": "2026-12-06T00:00:02Z",
            "type": "gate.verdict",
            "source": "swarm",
            "correlation_id": "corr-x6",
            "task_id": "T-1",
            "payload": {},
            "msg_id": "m2",
        },
    ]


def test_tampered_chain_fails_at_exact_seq():
    proof = verify(_chain(4, tamper_prev_at=2), source="ledger")
    assert proof["verdict"] == "event-mismatch"
    assert proof["at_seq"] == 2
    assert proof["chain"] is True


def test_intact_chain_verifies():
    proof = verify(_chain(3), source="ledger")
    assert proof["verdict"] == "intact"
    assert proof["cites"] == ["seq:0", "seq:1", "seq:2"]


def test_chain_gap_names_missing_seq():
    events = _chain(4)
    del events[2]
    proof = verify(events, source="ledger")
    assert proof["verdict"] == "gap-at-seq-2"
    assert proof["at_seq"] == 2


def test_local_rows_prove_local_only_never_intact(tmp_path):
    for event in _local_events():
        assert "hash" not in event and "prev" not in event
    proof = verify(_local_events(), source="local")
    assert proof["verdict"] == "local-only"
    assert proof["verdict"] != "intact"
    assert proof["complete"] is True
    assert proof["cites"] == ["msg_id:m1", "msg_id:m2"]
    assert set(proof["inventory"]) == {"task.transition", "gate.verdict"}


def test_rotated_local_log_plus_ledger_fixture_proves_ledger_only(tmp_path, monkeypatch):
    corr = "x6-rotated-away-corr"
    local = collect(corr, root=str(tmp_path), source="local")
    assert local["source"] == "local"
    assert local["state"] == "ok"
    assert local["events"] == []

    monkeypatch.setattr(
        substrate_client,
        "mcp_call_outcome",
        lambda tool, args: substrate_client.Outcome("ok", _chain(3)),
    )
    assert ledger_proof.LEDGER_TOOL == "events_query"
    got = collect(corr, source="ledger")
    assert got["state"] == "ok"
    proof = verify(got)
    assert proof["source"] == "ledger"
    assert proof["verdict"] == "intact"


def test_disagreement_resolves_to_ledger():
    local_proof = verify(_local_events(), source="local")
    ledger_proof_result = verify(_chain(3), source="ledger")
    res = resolve_dispute(local_proof, ledger_proof_result, correlation_id="corr-x6")
    assert res["decision"] == "ledger-governs"
    assert res["disagreement"] is True
    assert res["account"] == ledger_proof_result
    assert res["tee"]["type"] == "ledger.disagreement"
    assert res["tee"]["payload"]["decision"] == "ledger-governs"


def test_unreachable_ledger_is_unverifiable_never_intact(monkeypatch):
    monkeypatch.setattr(
        substrate_client,
        "mcp_call_outcome",
        lambda tool, args: substrate_client.Outcome("unreachable"),
    )
    got = collect("x6-down-corr", source="ledger")
    assert got["state"] == "unavailable"
    assert "events_query" in got["dependency"]
    proof = verify(got)
    assert proof["verdict"] == "unverifiable"
    assert proof["verdict"] != "intact"
