"""CF-SWARM-09: the receiving side of Realm foreign dispatch.

Each realm authenticates with its own key (`SWARM_REALM_KEY_<REALM>`): every receiver call carries an HMAC over the
operation, dispatch, epoch and body. Without a live receiver nothing is offered and dispatch stays refused. An offered
task carries the running mark (token = dispatch id), so no local session starts on it, and its return passes the same
result checks as a local session's.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..foreign_dispatch import dispatch_id_for
from .config import REALM_KEY_PREFIX
from .core import Plane, Record, bounded, each, ident, number, text

FEATURE = "CF-SWARM-09"
RECEIVER_TTL_S = 90.0
_REALM = re.compile(r"[A-Za-z0-9_]{1,64}")
KeyFor = Callable[[str], str | None]


def env_key(realm: str) -> str | None:
    return os.environ.get(f"{REALM_KEY_PREFIX}{realm.upper()}")


@dataclass(frozen=True)
class SwarmRealmOffer:
    dispatch_id: str
    task_id: str
    realm: str
    workspace: str
    epoch: int
    state: str


@dataclass(frozen=True)
class SwarmRealmReturn:
    workspace: str
    summary: str
    evidence: tuple[str, ...]
    digest: str = ""  # of the produced artifact
    checks: dict[str, Any] | None = None  # task.result `evidence`: tests and deslop, required of a code patch

    def body(self) -> str:
        return json.dumps([self.workspace, self.summary, list(self.evidence), self.digest, self.checks], sort_keys=True)


def sign(key: str, operation: str, dispatch_id: str, epoch: int, body: str = "") -> str:
    message = json.dumps([operation, dispatch_id, epoch, body]).encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def _authenticate(realm: str, signature: str, operation: str, dispatch_id: str, epoch: int, body: str,
                  key_for: KeyFor) -> None:
    key = key_for(realm) if _REALM.fullmatch(realm) else None
    if not key or len(key) < 32 or not hmac.compare_digest(sign(key, operation, dispatch_id, epoch, body), str(signature)):
        raise SwarmError(ErrorCode.E_POLICY, f"realm {realm!r} is not authenticated")


def announce(plane: Plane, realm: str, *, at: int, signature: str, key_for: KeyFor = env_key) -> None:
    """Receiver liveness: offers are made only to a realm heard from within the last 90 s. `at` is the signed epoch
    second, so a captured announcement ages out with it."""
    _authenticate(realm, signature, "announce", realm, 0, str(at), key_for)
    with plane.tx():
        if abs(plane.now() - number(at, "at")) > RECEIVER_TTL_S:
            raise SwarmError(ErrorCode.E_POLICY, f"realm {realm!r}: announcement is stale")
        record = plane.create(FEATURE, f"receiver:{realm}", {"kind": "receiver"})
        record.data["at"] = max(at, record.data.get("at", 0))
        plane.save(record)


def _unmark(plane: Plane, record: Record) -> None:
    """Clear the running mark, only while it is this dispatch's."""
    task_id = record.data["task_id"]
    if plane.store.get(task_id)["notes_json"].get("running_token") == record.key:
        plane.store.set_notes(task_id, running=None, running_deadline=None, running_token=None)


def _view(record: Record) -> SwarmRealmOffer:
    d = record.data
    return SwarmRealmOffer(record.key, d["task_id"], d["realm"], d["workspace"], d["epoch"], record.state)


def offer(plane: Plane, task_id: str, *, realm: str, workspace: str, ack_within_s: float = 60.0,
          deadline_s: float = 3600.0) -> SwarmRealmOffer:
    ident(workspace, "workspace")
    number(ack_within_s, "ack_within_s", minimum=1)
    number(deadline_s, "deadline_s", minimum=1)
    with plane.tx():
        receiver = plane.get(FEATURE, f"receiver:{realm}")
        if receiver is None or plane.now() - receiver.data["at"] > RECEIVER_TTL_S:
            raise SwarmError(ErrorCode.E_DEP, f"no live receiver for realm {realm!r}; dispatch refused")
        task = plane.store.get(task_id)
        if task["state"] not in ("CLAIMED", "IN_PROGRESS"):
            raise SwarmError(ErrorCode.E_CONTRACT, f"{task_id} is {task['state']}; only a leased task can be offered")
        prior = [r for r in plane.records(FEATURE) if r.data.get("task_id") == task_id]
        live = next((r for r in prior if r.state in ("offered", "accepted", "running")), None)
        if live is not None:
            if live.data["realm"] != realm or live.data["workspace"] != workspace:
                raise SwarmError(ErrorCode.E_POLICY,
                                 f"{task_id} already has a live offer to {live.data['realm']!r} "
                                 f"on {live.data['workspace']!r}; refusing it for {realm!r} on {workspace!r}")
            return _view(live)
        notes = task["notes_json"]
        if notes.get("gate") or notes.get("workbook_ref") or notes.get("required_workbooks"):
            raise SwarmError(ErrorCode.E_POLICY, f"{task_id}: gate and workbook tasks are not offered to a realm")
        if notes.get("running") is not None:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{task_id} is already being worked")
        epoch = len(prior) + 1
        dispatch_id = dispatch_id_for(task["correlation_id"], f"{task_id}#{epoch}", max(1, task["attempt"]))
        record = plane.create(FEATURE, dispatch_id, {
            "task_id": task_id, "realm": realm, "workspace": workspace, "epoch": epoch,
            "ack_by": plane.now() + ack_within_s, "deadline": plane.now() + deadline_s})
        plane.store.set_notes(task_id, running=plane.now(), running_deadline=record.data["deadline"],
                              running_token=dispatch_id)
        plane.emit("swarm.realm.offered", {"dispatch_id": dispatch_id, "realm": realm, "epoch": epoch},
                   correlation_id=task["correlation_id"], task_id=task_id)
    return _view(record)


def _current(plane: Plane, dispatch_id: str, epoch: int, operation: str, body: str, signature: str,
             key_for: KeyFor) -> Record:
    record = plane.require(FEATURE, dispatch_id)
    _authenticate(record.data["realm"], signature, operation, dispatch_id, epoch, body, key_for)
    if epoch != record.data["epoch"]:
        raise SwarmError(ErrorCode.E_POLICY, f"{dispatch_id}: stale epoch {epoch}")
    newer = plane.store.conn.execute(
        "SELECT 1 FROM dp_records WHERE feature=? AND CAST(json_extract(data,'$.epoch') AS INTEGER)>?"
        " AND json_extract(data,'$.task_id')=? LIMIT 1", (FEATURE, epoch, record.data["task_id"])).fetchone()
    if newer is not None:
        raise SwarmError(ErrorCode.E_POLICY, f"{dispatch_id}: stale epoch {epoch}")
    return record


def accept(plane: Plane, dispatch_id: str, *, epoch: int, signature: str, key_for: KeyFor = env_key) -> SwarmRealmOffer:
    with plane.tx():
        record = _current(plane, dispatch_id, epoch, "accept", "", signature, key_for)
        if record.state == "offered":
            if plane.now() > record.data["ack_by"]:
                raise SwarmError(ErrorCode.E_TIMEOUT, f"{dispatch_id}: acknowledgement window closed")
            plane.move(record, "accepted", actor=f"realm:{record.data['realm']}")
    return _view(record)


def bind(plane: Plane, dispatch_id: str, *, epoch: int, sandbox_id: str, signature: str,
         key_for: KeyFor = env_key) -> SwarmRealmOffer:
    ident(sandbox_id, "sandbox_id")
    with plane.tx():
        record = _current(plane, dispatch_id, epoch, "bind", sandbox_id, signature, key_for)
        if record.state == "accepted":
            record.data["sandbox_id"] = sandbox_id
            if plane.store.get(record.data["task_id"])["state"] == "CLAIMED":
                plane.store.transition(record.data["task_id"], "IN_PROGRESS", actor=f"realm:{record.data['realm']}",
                                       reason="realm sandbox bound")
            plane.move(record, "running", actor=f"realm:{record.data['realm']}")
        elif record.state != "running" or record.data.get("sandbox_id") != sandbox_id:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{dispatch_id} is {record.state}")
        elif plane.now() > record.data["deadline"]:
            raise SwarmError(ErrorCode.E_TIMEOUT, f"{dispatch_id}: lease is past its deadline; sweep expires it")
    return _view(record)


def deliver(plane: Plane, dispatch_id: str, result: SwarmRealmReturn, *, epoch: int, signature: str,
            key_for: KeyFor = env_key) -> SwarmRealmOffer:
    """Evidence moves the task to review, once, through the same checks as a session's result."""
    from ..results import apply_result, check_manual_transition, validate_result  # lazy: the sweep hook stays light

    text(result.summary, "summary")
    text(result.digest, "digest", 200)
    evidence = [ident(e, "evidence") for e in bounded(result.evidence, "evidence", 100)]
    if not evidence:
        raise SwarmError(ErrorCode.E_INPUT, "a return needs evidence")
    with plane.tx():
        record = _current(plane, dispatch_id, epoch, "return", result.body(), signature, key_for)
        if result.workspace != record.data["workspace"]:
            raise SwarmError(ErrorCode.E_POLICY, "a receiver may act only on the offered workspace")
        if record.state == "returned":
            return _view(record)
        if record.state != "running" or plane.now() > record.data["deadline"]:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{dispatch_id} is {record.state} or past its deadline")
        task_id = record.data["task_id"]
        actor = f"realm:{record.data['realm']}"
        task = plane.store.get(task_id)
        if task["notes_json"].get("running_token") != dispatch_id:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{dispatch_id}: the task has moved on")
        check_manual_transition(plane.store, task_id, "IN_REVIEW")
        produced: dict[str, Any] = {
            "task_id": task_id, "state": "IN_REVIEW", "summary_md": result.summary, "metrics": {},
            "outputs": [{"kind": task["capability"], "uri": uri, "version": "1", "digest": result.digest}
                        for uri in evidence]}
        if result.checks is not None:
            produced["evidence"] = result.checks
        apply_result(plane.store, task, agent_id=actor, result=validate_result(produced, task_id=task_id), meta={},
                     emit=plane.emit, mode="headless")
        _unmark(plane, record)
        record.data["summary"] = result.summary
        plane.move(record, "returned", actor=actor)
        plane.emit("swarm.realm.returned", {"dispatch_id": dispatch_id, "realm": record.data["realm"],
                                            "evidence": len(evidence)}, task_id=task_id)
    return _view(record)


def sweep(plane: Plane) -> None:
    with plane.tx():
        def overdue(record: Record) -> bool:
            return "ack_by" in record.data and (
                (record.state == "offered" and plane.now() > record.data["ack_by"])
                or (record.state == "accepted" and plane.now() > record.data["deadline"])
                or (record.state == "running" and plane.now() > record.data["deadline"]))

        def expire(record: Record) -> None:
            plane.move(record, "expired", actor="sweep")
            _unmark(plane, record)

        each(expire, list(filter(overdue, plane.records(FEATURE))))
