"""Answer a HITL queue item through the append-only ledger client (U16).

This is the python-side half of ``POST /api/hitl/queue/:item_id/answer`` in the
Phoenix control plane: the Elixir controller shells out to ``python3 -m
swarm.hitl_queue_answer`` (see `.planning/phases/PHOENIX/U16/PLAN.md` for the
pinned seam) so the append-only store stays the single writer — no second
HMAC-chain implementation in Elixir.

Semantics come from the store, unchanged: the approver allowlist is checked
(``E-POLICY``) before any idempotent replay, exactly one answer record is ever
appended per item, and retries return the recorded winner. This module adds
only three things on top: the idempotency key derived from the queue item id,
the pre-answer migration of the JSON companion (items must exist in the store
before they can be answered), a sibling refusal-audit line for ``E-POLICY``
refusals, and — after a successful answer — a sync of the JSON companion from
``store.ledger_view()`` so the read-only Elixir queue view unblocks.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .errors import ErrorCode, SwarmError
from .hitl_ledger import load_ledger, save_json
from .hitl_ledger_store import (
    AnswerRequest,
    HitlDecision,
    HitlLedgerClient,
    HitlLedgerStore,
    answer_approval_token,
    ledger_content_digest,
    migrate_approval_token,
)

__all__ = ["answer_queue_item", "queue_idempotency_key", "refusals_path"]

_PREFIX = "queue-answer:"


def queue_idempotency_key(item_id: str) -> str:
    """The one idempotency key for answering ``item_id`` from the queue."""
    return f"{_PREFIX}{item_id.strip()}"


def refusals_path(store_path: Path) -> Path:
    """Sibling audit file: one JSONL line per ``E-POLICY`` refusal."""
    return store_path.with_name(store_path.name + ".refusals.jsonl")


def _audit_refusal(store_path: Path, item_id: str, approver: str, reason: str) -> None:
    line = {"item_id": item_id, "approver": approver, "error": ErrorCode.E_POLICY.value, "reason": reason}
    with refusals_path(store_path).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True) + "\n")


def answer_queue_item(
    client: HitlLedgerClient,
    item_id: str,
    answer: str,
    approver: str,
    *,
    seed_json: Path | None = None,
    approver_proof: str | None = None,
    migrator_proof: str | None = None,
) -> HitlDecision:
    """Record ``answer`` for a queue item, or return the recorded winner.

    ``seed_json`` (the HITL_DECISIONS.json companion) is migrated into the
    store first — idempotent, and the migrator must be an authorized approver,
    so an unauthorized caller is refused at migration, before any answer
    attempt. After a successful answer (or a winner return) the companion is
    rewritten from the store view so file-ledger readers see the item answered.
    An ``E-POLICY`` refusal appends one audit line and re-raises; the store
    itself is never appended on refusal.
    """
    store = client.store
    try:
        if seed_json is not None:
            # Migrate only an item the store does not know yet: re-migrating the
            # post-answer synced companion would append a superseding snapshot
            # on every retry (the synced status/answer differ from the seed).
            known = {r.item_id for r in store.records() if r.kind == "item"}
            if item_id.strip() not in known:
                store.migrate_from_json(seed_json, migrator=approver, migrator_proof=migrator_proof)
        decision = client.record_answer(AnswerRequest(
            item_id=item_id.strip(),
            answer=answer.strip(),
            approver=approver.strip(),
            approver_proof=approver_proof,
            idempotency_key=queue_idempotency_key(item_id),
        ))
    except SwarmError as exc:
        if exc.code is ErrorCode.E_POLICY:
            _audit_refusal(store.path, item_id.strip(), approver.strip(), str(exc))
        raise
    if seed_json is not None:
        save_json(store.ledger_view(), seed_json)
    return decision


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarm.hitl_queue_answer")
    parser.add_argument("--store", required=True, help="append-only HITL ledger store path (.jsonl)")
    parser.add_argument("--item-id", required=True)
    parser.add_argument("--answer", required=True)
    parser.add_argument("--approver", required=True)
    parser.add_argument("--json", default=None,
                        help="HITL_DECISIONS.json companion: seed migration + post-answer sync")
    args = parser.parse_args(argv)
    client = HitlLedgerClient(HitlLedgerStore(args.store))
    _env_key = os.environ.get("SWARM_HITL_LEDGER_KEY") or os.environ.get("SWARM_SIGNING_KEY") or ""
    _proof = None
    _migrator_proof = None
    if _env_key:
        try:
            _proof = answer_approval_token(
                _env_key, args.approver.strip(),
                item_id=args.item_id.strip(), answer=args.answer.strip(),
                idempotency_key=queue_idempotency_key(args.item_id),
                store_id=str(Path(args.store).resolve()),
            )
            if args.json:
                _ledger = load_ledger(Path(args.json), Path(args.json))
                _migrator_proof = migrate_approval_token(
                    _env_key, args.approver.strip(),
                    ledger_digest=f"{ledger_content_digest(_ledger)}:{Path(args.store).resolve()}",
                )
        except (UnicodeEncodeError, ValueError):
            _proof = None
            _migrator_proof = None
    try:
        decision = answer_queue_item(
            client, args.item_id, args.answer, args.approver,
            seed_json=Path(args.json) if args.json else None,
            approver_proof=_proof,
            migrator_proof=_migrator_proof,
        )
    except SwarmError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1 if exc.code is ErrorCode.E_POLICY else 2
    print(json.dumps({
        "item_id": decision.item_id,
        "answer": decision.answer,
        "approver": decision.approver,
        "idempotency_key": decision.idempotency_key,
        "seq": decision.seq,
        "prev_hash": decision.prev_hash,
        "hash": decision.hash,
        "already_recorded": decision.already_recorded,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
