"""Client side of CF-SWARM-11 (human questions), CF-SWARM-12 (loop contract pin) and CF-SWARM-13 (run roots)."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import loop_contract
from ..errors import ErrorCode, SwarmError
from ..hitl_ledger_store import AnswerRequest, HitlDecision, HitlLedgerStore, answer_approval_token
from ..hitl_queue_answer import queue_idempotency_key
from .core import Plane
from .remote import Remote

QUESTION_TTL = timedelta(hours=24)


def verify_contract(plane: Plane, remote: Remote, *, run_id: str, host: str) -> str:
    """conformant | drifted | unverified: never conformant unless the registry answered for this run."""
    guards = json.dumps(loop_contract.GUARD_CATALOGUE, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    version = loop_contract.CONTRACT_VERSION
    pin = {"name": loop_contract.CONTRACT_NAME, "version": version if "." in version else f"{version}.0",
           "digest": hashlib.sha256(guards.encode()).hexdigest()}
    made = remote.create("CF-SWARM-12", {**pin, "host": host, "runId": run_id})
    state = "unverified"
    registry: str | None = None
    if made.ok:
        key = str(made.record.get("key"))
        remote.act("CF-SWARM-12", key, "verify", {"runId": run_id})
        live = remote.query("CF-SWARM-12", "status", {"key": key})
        state = str((live.body.get("result") or {}).get("live", "unverified")) if live.ok else "unverified"
        if state == "drifted":
            published = remote.query("CF-SWARM-12", "published", {"name": pin["name"]})
            registry = ((published.body.get("result") or {}).get("published") or {}).get("digest")
    if state != "conformant":
        plane.emit("swarm.contract.drift", {"state": state, "local_digest": pin["digest"], "registry_digest": registry},
                   correlation_id=run_id)
    return state


def seal_run(remote: Remote, graph_id: str) -> str:
    """Root the finished run's gate evidence. "pending:..." while the server does not see a sealable run."""
    preview = remote.query("CF-SWARM-13", "preview", {"runId": graph_id})
    result: Any = preview.body.get("result") if preview.ok else None
    if not isinstance(result, dict):
        return "pending:unreachable"
    if not result.get("terminal") or not result.get("root"):
        return "pending:not-terminal" if not result.get("terminal") else "pending:no-gate-evidence"
    made = remote.create("CF-SWARM-13", {"runId": graph_id, "root": result["root"]})
    if not made.ok:
        return f"pending:{made.status}"
    # a create answers with the record as it was before the server acted on it
    current = remote.get("CF-SWARM-13", str(made.record.get("key")))
    return str((current.record if current.ok else made.record).get("state"))


@dataclass
class HitlRelay:
    """Open questions of one HITL ledger go to the Substrate bus; a human's answer comes back into the ledger once."""

    remote: Remote
    store: HitlLedgerStore
    signing_key: str
    approver: str
    graph_id: str
    project: str
    late: set[str] = field(default_factory=set)

    def sync(self) -> list[str]:
        """Relay what is open and apply what was answered; returns the ids answered by this call."""
        return [item.id for item in self.store.ledger_view().items if self._one(item)]

    def _one(self, item: Any) -> bool:
        fingerprint = hashlib.sha256(f"{self.store.path.resolve()}\0{item.id}".encode()).hexdigest()[:32]
        if item.status == "OPEN":
            made = self.remote.create("CF-SWARM-11", {
                "fingerprint": fingerprint, "swarmTaskId": item.id[:128], "graphId": self.graph_id,
                "project": self.project, "header": (item.header or item.id)[:200],
                "question": (item.question or item.header or item.id)[:4000],
                **({"why": item.why[:2000]} if item.why else {}),
                "options": [{"label": o.label[:200]} for o in item.options[:8]],
                "expiresAt": _later(QUESTION_TTL)})
            record = made.record
        else:
            record = self.remote.get("CF-SWARM-11", fingerprint).record
        answer = (record.get("data") or {}).get("answer")
        if record.get("state") != "answered" or not isinstance(answer, dict):
            return False
        if item.status != "OPEN":
            self._late(item.id, fingerprint, str(answer.get("answer")), str(item.answer))
            return False
        decision = self._apply(item.id, str(answer["answer"]))
        if decision.already_recorded:
            self._late(item.id, fingerprint, str(answer["answer"]), decision.answer)
        return not decision.already_recorded

    def _apply(self, item_id: str, answer: str) -> HitlDecision:
        answer = answer.strip()
        key = queue_idempotency_key(item_id)
        proof = answer_approval_token(self.signing_key, self.approver, item_id=item_id, answer=answer,
                                      idempotency_key=key, store_id=str(self.store.path.resolve()))
        return self.store.record_answer(item_id, answer, self.approver, key, approver_proof=proof)

    def _late(self, item_id: str, fingerprint: str, remote_answer: str, first: str) -> None:
        if remote_answer.strip() != first.strip() and item_id not in self.late:
            if self.remote.publish("swarm.hitl.late-answer", f"late answer to {item_id}",
                                   {"fingerprint": fingerprint, "answer": remote_answer[:4000]},
                                   graph_id=self.graph_id, key=f"swarm-hitl-late:{fingerprint}"):
                self.late.add(item_id)


def hitl_relay(remote: Remote, env: Mapping[str, str], *, path: str, approver: str, graph_id: str,
               project: str) -> HitlRelay:
    key = env.get("SWARM_HITL_LEDGER_KEY") or env.get("SWARM_SIGNING_KEY") or ""
    if not (path and approver and key):
        raise SwarmError(ErrorCode.E_INPUT, "relaying questions needs SWARM_DATAPLANE_HITL_STORE, "
                                            "SWARM_DATAPLANE_HITL_APPROVER and the HITL ledger key")
    return HitlRelay(remote, HitlLedgerStore(Path(path)), key, approver, graph_id, project)


class SubstrateAnswerTransport:
    """`SubstrateHitlTransport`: the local ledger decides first, then the bus is told the question is settled."""

    def __init__(self, store: HitlLedgerStore, remote: Remote) -> None:
        self.store, self.remote = store, remote

    def record_answer(self, request: AnswerRequest) -> HitlDecision:
        decision = self.store.record_answer(request.item_id, request.answer, request.approver,
                                            request.idempotency_key, approver_proof=request.approver_proof)
        fingerprint = hashlib.sha256(f"{self.store.path.resolve()}\0{request.item_id}".encode()).hexdigest()[:32]
        # refused without an operator token; the runner's relay then records the bus answer as late if it differs
        self.remote.query("CF-SWARM-11", "submit", {"key": fingerprint, "answer": decision.answer[:4000]})
        return decision


def _later(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="seconds").replace("+00:00", "Z")
