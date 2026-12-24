"""U28: landed anchor_position computation + dry-run publish intent (G2, HITL-05).

Dry-run slice only: the computed root is a deterministic local digest (honestly
prefixed ``dry-run-anchor:``), never a live devnet root. The dry-run path records
approval intent through the U34 ledger client exactly once (duplicate returns the
winner); the live path refuses typed with zero appends — ``E-POLICY`` without a
recorded named-approver authorization, ``E-DEP`` (deferred transport) with one.
No live calls anywhere.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.anchor_proof import (
    FIXTURE_APPROVER,
    anchor_position,
    anchor_section,
    record_anchor_intent,
)
from swarm.errors import ErrorCode, SwarmError
from swarm.hitl_ledger import HitlItem, HitlLedger, HitlOption
from swarm.hitl_ledger_store import (
    HitlLedgerClient,
    HitlLedgerStore,
    answer_approval_token,
    ledger_content_digest,
    migrate_approval_token,
)
from swarm import substrate_handoff as hand_mod

HOUR = "2026-12-06T01:00Z"
CORR = "corr-u28"
_KEY = "u28-anchor-signing-key-0123456789"
_OPERATOR = "operator-name"


def _events(n: int = 3) -> list[dict]:
    events: list[dict] = []
    prev = "genesis"
    for i in range(n):
        digest = f"hash-{i}"
        events.append({
            "seq": i, "hash": digest, "prev": prev, "msg_id": f"m{i}",
            "ts": f"2026-12-06T01:00:0{i}Z", "type": "task.transition",
            "source": "swarm", "correlation_id": CORR,
        })
        prev = digest
    return events


def _intent_proof(store: HitlLedgerStore, position: dict, approver: str) -> str:
    """The approval proof for exactly the answer `record_anchor_intent` appends for `position`."""
    root = position["root"]
    return answer_approval_token(
        _KEY, approver, item_id="HITL-05",
        answer=f"anchor_position dry-run intent root={root} hour={position['hour']} "
               f"correlation_id={position['correlation_id']}",
        idempotency_key=f"anchor-intent:HITL-05:{approver}:{root}",
        store_id=str(store.path.resolve()))


def _client(tmp_path: Path) -> tuple[HitlLedgerStore, HitlLedgerClient]:
    ledger = HitlLedger(
        items=[HitlItem(
            id="HITL-05", phase="XSTACK", header="anchor publish approver",
            question="Who is the named approver for the first live anchor publish?",
            why="No live publish without a named approver record (HITL-05).",
            options=[HitlOption(label="named approver", description="recorded in the U34 ledger")],
            default="", blocking=True,
        )],
        phase_blockers={"XSTACK": ["HITL-05"]},
    )
    store_path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(
        store_path, signing_key=_KEY,
        authorized_approvers={FIXTURE_APPROVER, _OPERATOR}, migrator=_OPERATOR,
        migrator_proof=migrate_approval_token(
            _KEY, _OPERATOR,
            ledger_digest=f"{ledger_content_digest(ledger)}:{store_path.resolve()}"),
    )
    store.migrate_ledger(ledger)
    return store, HitlLedgerClient(store)



def _intent_proof(store: HitlLedgerStore, position: dict, who: str) -> str:
    """Bound answer proof record_anchor_intent forwards to the store."""
    return answer_approval_token(
        _KEY, who, item_id="HITL-05",
        answer=(f"anchor_position dry-run intent root={position['root']} "
                f"hour={position['hour']} correlation_id={position['correlation_id']}"),
        idempotency_key=f"anchor-intent:HITL-05:{who}:{position['root']}",
        store_id=str(store.path.resolve()))

def _answers(store: HitlLedgerStore) -> list:
    return [r for r in store.records() if r.kind == "answer"]


def test_anchor_position_is_deterministic_twice_identical():
    first = anchor_position(CORR, hour=HOUR, events=_events())
    second = anchor_position(CORR, hour=HOUR, events=_events())
    assert first == second
    assert first["status"] == "anchored"
    assert first["root"].startswith("dry-run-anchor:")
    assert first["hour"] == HOUR
    assert first["event_count"] == 3
    assert first["verify_entrypoint"] == "anchor_position"
    assert first["mode"] == "dry-run"


def test_anchor_position_ignores_event_key_order_but_not_content():
    events = _events()
    rekeyed = [dict(reversed(list(e.items()))) for e in events]
    assert anchor_position(CORR, hour=HOUR, events=rekeyed)["root"] == \
        anchor_position(CORR, hour=HOUR, events=events)["root"]
    tampered = _events()
    tampered[1] = {**tampered[1], "hash": "forged"}
    assert anchor_position(CORR, hour=HOUR, events=tampered)["root"] != \
        anchor_position(CORR, hour=HOUR, events=events)["root"]
    reordered = list(reversed(_events()))
    assert anchor_position(CORR, hour=HOUR, events=reordered)["root"] != \
        anchor_position(CORR, hour=HOUR, events=events)["root"]


def test_anchor_position_binds_correlation_and_hour():
    base = anchor_position(CORR, hour=HOUR, events=_events())["root"]
    assert anchor_position("other-corr", hour=HOUR, events=_events())["root"] != base
    assert anchor_position(CORR, hour="2026-12-06T02:00Z", events=_events())["root"] != base
    assert anchor_position(CORR, hour=HOUR, events=[])["root"] != base


def test_anchor_position_rejects_malformed_input():
    with pytest.raises(ValueError):
        anchor_position("", hour=HOUR, events=_events())
    with pytest.raises(ValueError):
        anchor_position(CORR, hour="  ", events=_events())
    with pytest.raises(ValueError):
        anchor_position(CORR, hour=HOUR, events=["not-a-mapping"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        anchor_position(CORR, hour=HOUR, events=[{"msg": "\ud800"}])


def test_anchor_section_from_computed_position_is_exactly_the_x7_shape():
    section = anchor_section(anchor_position(CORR, hour=HOUR, events=_events()))
    assert section == {
        "status": "anchored",
        "root": section["root"],
        "hour": HOUR,
        "event_count": 3,
        "verify_entrypoint": "anchor_position",
    }
    parsed = hand_mod.parse_anchor_section({"node_id": "T-u28", "anchor": section})
    assert parsed["status"] == "anchored" and parsed["root"] == section["root"]


def test_dry_run_records_intent_exactly_once_duplicate_returns_winner(tmp_path: Path):
    store, client = _client(tmp_path)
    position = anchor_position(CORR, hour=HOUR, events=_events())
    first = record_anchor_intent(position, client=client, approver=FIXTURE_APPROVER, dry_run=True,
                                 approver_proof=_intent_proof(store, position, FIXTURE_APPROVER))
    assert first["mode"] == "dry-run" and first["recorded"] is True
    assert first["approval"]["approver"] == FIXTURE_APPROVER
    assert first["approval"]["item_id"] == "HITL-05"
    assert position["root"] in first["approval"]["answer"]
    assert len(_answers(store)) == 1

    again = record_anchor_intent(position, client=client, approver=FIXTURE_APPROVER, dry_run=True,
                                 approver_proof=_intent_proof(store, position, FIXTURE_APPROVER))
    assert again["recorded"] is False
    assert again["approval"]["already_recorded"] is True
    assert again["approval"]["seq"] == first["approval"]["seq"]
    assert again["approval"]["hash"] == first["approval"]["hash"]
    assert len(_answers(store)) == 1  # appended exactly once


def test_live_without_recorded_approval_refused_typed_zero_appends(tmp_path: Path):
    store, client = _client(tmp_path)
    position = anchor_position(CORR, hour=HOUR, events=_events())
    for approver in (_OPERATOR, FIXTURE_APPROVER):
        with pytest.raises(SwarmError) as excinfo:
            record_anchor_intent(position, client=client, approver=approver, dry_run=False)
        assert excinfo.value.code is ErrorCode.E_POLICY
        assert "HITL-05" in str(excinfo.value)
    assert _answers(store) == []


def test_live_with_recorded_approval_is_deferred_typed_zero_appends(tmp_path: Path):
    store, client = _client(tmp_path)
    position = anchor_position(CORR, hour=HOUR, events=_events())
    record_anchor_intent(position, client=client, approver=FIXTURE_APPROVER, dry_run=True,
                         approver_proof=_intent_proof(store, position, FIXTURE_APPROVER))
    assert len(_answers(store)) == 1
    with pytest.raises(SwarmError) as excinfo:
        record_anchor_intent(position, client=client, approver=FIXTURE_APPROVER, dry_run=False)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert len(_answers(store)) == 1  # live path appended nothing


def test_dry_run_unauthorized_approver_refused_by_store(tmp_path: Path):
    store, client = _client(tmp_path)
    position = anchor_position(CORR, hour=HOUR, events=_events())
    with pytest.raises(SwarmError) as excinfo:
        record_anchor_intent(position, client=client, approver="mallory", dry_run=True,
                             approver_proof=_intent_proof(store, position, "mallory"))
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert _answers(store) == []


def test_record_intent_rejects_rootless_position_without_appending(tmp_path: Path):
    store, client = _client(tmp_path)
    pending = {"status": "pending", "correlation_id": CORR, "hour": HOUR, "root": None}
    with pytest.raises(SwarmError) as excinfo:
        record_anchor_intent(pending, client=client, approver=FIXTURE_APPROVER, dry_run=True)
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert _answers(store) == []
