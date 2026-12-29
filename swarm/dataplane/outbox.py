"""CF-SWARM-03 and gate results: a bounded local outbox over rows the Task Store already keeps.

The outbox is a cursor into an append-only table, so a local write never waits on the server. Delivery is in order,
backs off while the server is unreachable, and counts the oldest rows it gives up when the backlog passes its bound.
"""
from __future__ import annotations

import itertools
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..sync_queue import backoff_seconds
from .core import Plane
from .remote import Remote, Reply

CAPACITY = 1000
BATCH = 50


@dataclass(frozen=True)
class SwarmExportStatus:
    sent: int
    rejected: int
    pending: int
    overflow: int


def store_id(plane: Plane) -> str:
    """A random id generated once and kept in the store: idempotency keys built from it never repeat on another host
    or in a recreated store."""
    conn = plane.store.conn
    with plane.tx():
        legacy = conn.execute("SELECT data FROM dp_records WHERE feature='store' AND key='id'").fetchone()
        if legacy is not None:
            return str(json.loads(legacy[0])["id"])
        conn.execute(
            "INSERT OR IGNORE INTO dp_records (feature, key, state, revision, data, created_at, updated_at)"
            " VALUES ('CF-SWARM-03','store:id','set',0,?,?,?)", (json.dumps({"id": uuid.uuid4().hex[:16]}), plane.now(), plane.now()))
        row = conn.execute("SELECT data FROM dp_records WHERE feature='CF-SWARM-03' AND key='store:id'").fetchone()
    return str(json.loads(row[0])["id"])


def _load(plane: Plane, stream: str) -> tuple[int, int, float, int]:
    row = plane.store.conn.execute(
        "SELECT cursor, attempt, retry_at, overflow FROM dp_outbox WHERE stream=?", (stream,)).fetchone()
    return (0, 0, 0.0, 0) if row is None else (int(row[0]), int(row[1]), float(row[2]), int(row[3]))


def _save(plane: Plane, stream: str, cursor: int, attempt: int, retry_at: float, overflow: int) -> None:
    with plane.tx():
        plane.store.conn.execute(
            "INSERT INTO dp_outbox (stream, cursor, attempt, retry_at, overflow) VALUES (?,?,?,?,?) ON CONFLICT(stream)"
            " DO UPDATE SET cursor=MAX(dp_outbox.cursor, excluded.cursor), attempt=excluded.attempt,"
            " retry_at=excluded.retry_at, overflow=MAX(dp_outbox.overflow, excluded.overflow)",
            (stream, cursor, attempt, retry_at, overflow))


def drain(plane: Plane, stream: str, source: str, params: tuple[Any, ...],
          send: Callable[[Any], Reply], *, capacity: int = CAPACITY, batch: int = BATCH) -> SwarmExportStatus:
    """Send rows of `source` (a SELECT whose first column is a monotonic id, with no ORDER BY) past the cursor."""
    cursor, attempt, retry_at, overflow = _load(plane, stream)
    rows = f"SELECT * FROM ({source}) AS s WHERE s.id>?"
    conn = plane.store.conn
    backlog = int(conn.execute(f"SELECT COUNT(*) FROM ({rows})", (*params, cursor)).fetchone()[0])
    if backlog > capacity:
        excess = backlog - capacity
        dropped = conn.execute(f"{rows} ORDER BY s.id LIMIT 1 OFFSET ?", (*params, cursor, excess - 1)).fetchone()
        if dropped is None:
            return SwarmExportStatus(0, 0, 0, overflow)  # a concurrent drain took the backlog first
        cursor = int(dropped[0])
        overflow, backlog = overflow + excess, capacity
        _save(plane, stream, cursor, attempt, retry_at, overflow)
        plane.emit("swarm.transition.overflow", {"stream": stream, "dropped": excess, "total": overflow})
    if plane.now() < retry_at or not backlog:
        return SwarmExportStatus(0, 0, backlog, overflow)
    items = conn.execute(f"{rows} ORDER BY s.id LIMIT ?", (*params, cursor, batch)).fetchall()
    def safe_send(row: Any) -> Reply:
        try:
            return send(row)
        except Exception:  # noqa: BLE001 - a raising send is an unanswered send: stop, keep the cursor, retry later
            return Reply("down", {}, "send failed")

    # takewhile stops at the first unanswered send, so nothing after it is attempted
    done = list(itertools.takewhile(lambda pair: pair[1].status != "down", ((row, safe_send(row)) for row in items)))
    rejected = sum(reply.status == "refused" for _row, reply in done)
    if done:
        cursor = int(done[-1][0][0])
    failed = len(done) < len(items)
    attempt = attempt + 1 if failed else 0
    _save(plane, stream, cursor, attempt, plane.now() + backoff_seconds(attempt, stream) if failed else 0.0, overflow)
    return SwarmExportStatus(len(done) - rejected, rejected, backlog - len(done), overflow)


_TRANSITIONS = ("SELECT id, task_id, from_state, to_state, actor, reason, ts FROM transitions"
                " WHERE from_state IS NOT NULL AND from_state<>to_state")
_VERDICTS = ("SELECT v.id AS id, v.task_id, v.gate, v.verdict FROM verdicts v JOIN tasks t ON t.task_id=v.task_id"
             " WHERE t.correlation_id=?")


def export_transitions(plane: Plane, remote: Remote, *, host: str, store_id: str) -> SwarmExportStatus:
    def send(row: Any) -> Reply:
        _id, task_id, from_state, to_state, actor, reason, ts = tuple(row)
        return remote.create("CF-SWARM-03", {
            "host": host, "store": store_id, "taskId": str(task_id)[:128], "seq": int(_id), "from": from_state,
            "to": to_state, "event": (reason or to_state)[:64], "actor": str(actor or "")[:128],
            "at": _iso(float(ts))})
    return drain(plane, "transitions", _TRANSITIONS, (), send)


def export_gates(plane: Plane, remote: Remote, *, correlation_id: str, graph_id: str, store_id: str) -> SwarmExportStatus:
    """Gate results as ledger events whose action has a `gate` segment: the leaves CF-SWARM-13 seals."""
    def send(row: Any) -> Reply:
        _id, task_id, gate, verdict = tuple(row)
        stored = remote.publish(
            "swarm.gate.result", f"gate {gate} {verdict} {task_id}",
            {"task_id": task_id, "gate": gate, "verdict": verdict, "outcome": verdict},
            graph_id=graph_id, node_id=str(task_id), key=f"swarm-gate:{store_id}:{_id}")
        return Reply("ok" if stored else "down")
    return drain(plane, f"gates:{correlation_id}", _VERDICTS, (correlation_id,), send)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
