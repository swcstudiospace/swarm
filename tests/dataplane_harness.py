"""Shared setup for the data plane tests: a real Task Store, a fake clock and a few actors."""
from __future__ import annotations

from pathlib import Path

from swarm.clock import FakeClock
from swarm.dataplane.core import Actor, Plane
from swarm.taskstore import TaskStore

HUMAN = Actor("operator", human=True)
A01 = Actor("A01")


def open_plane(tmp_path: Path, clock: FakeClock | None = None) -> Plane:
    return Plane(TaskStore(tmp_path / ".swarm" / "tasks.db"), clock=clock or FakeClock())


def add_task(store: TaskStore, task_id: str, *path: str, corr: str = "run-1", **fields: object) -> None:
    fields.setdefault("capability", "code.patch")
    store.create(task_id=task_id, correlation_id=corr, **fields)
    for state in path:
        store.transition(task_id, state)


def add_done(store: TaskStore, task_id: str, **notes: object) -> None:
    """A finished task, walked through the ledger so transition readers see its history."""
    add_task(store, task_id, "VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW", "APPROVED", "DONE",
             notes=notes)


PLANNED = ("VALIDATED", "PLANNED")
CLAIMED = (*PLANNED, "CLAIMED")
RUNNING = (*CLAIMED, "IN_PROGRESS")
