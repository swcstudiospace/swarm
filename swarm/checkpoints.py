"""Checkpoint pairs: bind a swarm checkpoint to its substrate counterpart (X8).

One real sandboxed lane's Realm conflict/reconciliation state never reaches the
lane record, so the pair ``{swarm_checkpoint, substrate_checkpoint, at}`` is
recorded in ``notes.checkpoints`` — a plain JSON list, no schema change. All
writes go through :meth:`TaskStore.set_notes`, whose read-modify-write runs
under one write lock, so concurrent writers keep each other's keys. The outer
:meth:`TaskStore.transaction` here makes the read-append-write of the shared
``checkpoints`` list itself atomic across connections.
"""

from __future__ import annotations

import time
from typing import Any


def record_checkpoint_pair(
    taskstore: Any,
    task_id: str,
    swarm_checkpoint: str,
    substrate_checkpoint: str,
    *,
    at: float | None = None,
) -> dict[str, Any]:
    """Append ``{swarm_checkpoint, substrate_checkpoint, at}`` to ``notes.checkpoints``.

    Uses only ``taskstore.set_notes`` for the write (no taskstore.py change).
    Returns the recorded pair.
    """
    pair = {
        "swarm_checkpoint": swarm_checkpoint,
        "substrate_checkpoint": substrate_checkpoint,
        "at": time.time() if at is None else at,
    }
    with taskstore.transaction():
        notes = taskstore.get(task_id)["notes_json"]
        pairs = list(notes.get("checkpoints") or [])
        pairs.append(pair)
        taskstore.set_notes(task_id, checkpoints=pairs)
    return pair


def pair_for(task_row: dict[str, Any]) -> dict[str, Any] | None:
    """Return the latest checkpoint pair for a task row, or None when absent.

    A missing pair is not an error: tasks that never checkpointed simply have
    no ``notes.checkpoints`` entry (or an empty one).
    """
    notes = task_row.get("notes_json") or {}
    pairs = notes.get("checkpoints") or []
    if not isinstance(pairs, list) or not pairs:
        return None
    last = pairs[-1]
    return last if isinstance(last, dict) else None
