"""CF-SWARM-17: hold a task that keeps failing the same way, with its failure history grouped.

Signatures come from the FAILED rows of the transition ledger. `swarm_run.dispatchable` asks `holds` before it
retries a task.
"""
from __future__ import annotations

import hashlib
import itertools
import sqlite3
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, SwarmError
from .core import Actor, Plane, Record, text

FEATURE = "CF-SWARM-17"
THRESHOLD = 3
_VOLATILE = re.compile(r"0x[0-9a-f]+|\b[0-9a-f]{7,}\b|\d+")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SwarmFailureSignature:
    digest: str
    sample: str
    count: int


@dataclass(frozen=True)
class SwarmQuarantine:
    task_id: str
    state: str
    signature: str
    diagnosis: str


def signature(reason: str) -> str:
    """Digest of a failure reason with numbers, addresses and hashes removed."""
    return hashlib.sha256(_VOLATILE.sub("#", reason.lower()).strip().encode()).hexdigest()[:16]


def _inputs(task: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([task["title"], task["inputs"], task["acceptance"]], sort_keys=True).encode()).hexdigest()


def observe(plane: Plane, task_id: str) -> SwarmFailureSignature | None:
    """The latest signature and how many failures in a row carry it (since the last release)."""
    record = plane.get(FEATURE, task_id)
    after = record.data.get("baseline", 0) if record else 0
    rows = plane.store.conn.execute(
        "SELECT reason FROM transitions WHERE task_id=? AND to_state='FAILED' AND id>? ORDER BY id DESC",
        (task_id, after)).fetchall()
    if not rows:
        return None
    sample = rows[0][0] or ""
    digest = signature(sample)
    count = sum(1 for _ in itertools.takewhile(lambda row: signature(row[0] or "") == digest, rows))
    return SwarmFailureSignature(digest, sample[:500], count)


def view(plane: Plane, task_id: str) -> SwarmQuarantine:
    record = plane.require(FEATURE, task_id)
    return SwarmQuarantine(task_id, record.state, record.data["signature"], record.data.get("diagnosis", ""))


def holds(plane: Plane, task: dict[str, Any]) -> bool:
    """True when the retry that is due must not happen. Grouping failures fall back to the retry ceiling."""
    try:
        with plane.tx():
            record = plane.get(FEATURE, task["task_id"])
            if record is not None and record.state in ("quarantined", "diagnosed"):
                return True
            if record is not None and record.state == "released":
                plane.move(record, "retrying", actor="scheduler")
                if task["attempt"] >= task["max_attempts"]:
                    plane.store.update(task["task_id"], max_attempts=task["attempt"] + 1)
                return False
            seen = observe(plane, task["task_id"])
            if seen is None or seen.count < THRESHOLD:
                return False
            record = plane.create(FEATURE, task["task_id"], {})
            record.data.update(signature=seen.digest, sample=seen.sample, inputs=_inputs(task), diagnosis="")
            plane.move(record, "quarantined", actor="scheduler")
            plane.emit("swarm.task.quarantined", {"task_id": record.key, "signature": seen.digest, "count": seen.count},
                       correlation_id=task["correlation_id"], task_id=record.key)
            plane.emit("escalation.request", {"task_id": record.key, "reason_code": "E-CONTRACT",
                                              "evidence": [seen.sample],
                                              "options": ["diagnose and release", "cancel", "re-plan"]},
                       correlation_id=task["correlation_id"], task_id=record.key)
        return True
    except (SwarmError, sqlite3.OperationalError):
        _LOG.warning("quarantine check failed for %s; refusing the retry", task["task_id"], exc_info=True)
        raise  # a contract/lock failure is not evidence the task may retry
    except Exception:  # noqa: BLE001 - catalogue degradation: the existing retry ceiling still applies
        _LOG.warning("quarantine check failed for %s", task["task_id"], exc_info=True)
        return False


def diagnose(plane: Plane, task_id: str, diagnosis: str, *, actor: Actor) -> SwarmQuarantine:
    if not text(diagnosis, "diagnosis").strip():
        raise SwarmError(ErrorCode.E_INPUT, "diagnosis is empty")
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        record.data["diagnosis"] = diagnosis
        plane.move(record, "diagnosed", actor=actor.principal)
    return view(plane, task_id)


def release(plane: Plane, task_id: str, *, actor: Actor) -> SwarmQuarantine:
    with plane.tx():
        record: Record = plane.require(FEATURE, task_id)
        if not actor.human and _inputs(plane.store.get(task_id)) == record.data["inputs"]:
            raise SwarmError(ErrorCode.E_POLICY, "release needs a human or a changed input or contract")
        record.data["baseline"] = plane.store.conn.execute("SELECT COALESCE(MAX(id),0) FROM transitions").fetchone()[0]
        plane.move(record, "released", actor=actor.principal)
        plane.emit("swarm.task.released", {"task_id": task_id, "by": actor.principal}, task_id=task_id)
    return view(plane, task_id)
