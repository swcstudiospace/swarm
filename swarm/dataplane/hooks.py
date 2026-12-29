"""Where the scheduler meets the data plane. Every hook is a no-op until a store has data plane tables."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ..taskstore import TaskStore
from . import bids, budget, lanes, quarantine, realm, statechart, subagents, supervision
from .config import settings, statechart_shadow
from .core import Plane, each
from .schema import installed

_LOG = logging.getLogger(__name__)


def _used(store: TaskStore) -> bool:
    """Scheduler callers may pass a store double without a database; that one has no data plane."""
    conn = getattr(store, "conn", None)
    return conn is not None and installed(conn)


def sweep(store: TaskStore) -> None:
    """Time-based transitions and the shadow chart, once per scheduling pass. A failing sweep never stops dispatch.

    With SWARM_STATECHART=shadow the first pass installs the data plane tables (Plane): the shadow's records
    have nowhere to live otherwise, so enabling shadow is the operator's opt-in to those tables on this store.
    Without a connection there is nowhere to record them, so shadow is skipped (loudly in the log) instead.
    """
    requested = statechart_shadow()
    shadow = requested and getattr(store, "conn", None) is not None
    if requested and not shadow:
        _LOG.warning("SWARM_STATECHART=shadow but the store has no connection; shadow fold skipped")
    if not (shadow or _used(store)):
        return
    try:
        plane = Plane(store)  # installs the tables on a shadow-only store; see the docstring
    except Exception:  # noqa: BLE001 - shadow is additive; dispatch does not depend on its tables
        _LOG.warning("data plane unavailable", exc_info=True)
        return
    steps: list[Callable[[], object]] = [
        lambda: subagents.sweep(plane), lambda: lanes.sweep(plane), lambda: bids.sweep(plane), lambda: realm.sweep(plane)]
    if shadow:
        steps.append(lambda: statechart.ensure_shadow(plane))
    if shadow or plane.get(statechart.FEATURE, statechart.CHART_KEY) is not None:
        steps.append(lambda: statechart.fold(plane))
    def run(step: Callable[[], object]) -> None:
        try:
            step()
        except Exception:  # noqa: BLE001 - shadow and timers are additive; the scheduler's own rules still hold
            _LOG.warning("data plane sweep step failed", exc_info=True)

    each(run, steps)


def holds_retry(store: TaskStore, task: dict[str, Any]) -> bool:
    if not _used(store):
        return False
    plane = Plane(store)
    try:
        quarantine_on = "quarantine" in settings().triggers
    except Exception:  # noqa: BLE001 - a settings typo must not crash dispatch; the retry ceiling still applies
        _LOG.warning("data plane settings unreadable; quarantine trigger skipped", exc_info=True)
        quarantine_on = False
    return (quarantine_on and quarantine.holds(plane, task)) or any(
        task["task_id"] in pool.data["children"] for pool in plane.records(supervision.FEATURE, "escalated"))


def assignee(store: TaskStore, task: dict[str, Any]) -> str | None:
    """The agent a bid award or a lane move gave the task to; None leaves routing as it was."""
    owner = task.get("assigned_to")
    if not owner or not _used(store):
        return None
    plane = Plane(store)
    award = plane.get(bids.FEATURE, task["task_id"])
    epoch = int(task["notes_json"].get("lease_epoch") or 0)
    moved = plane.get(lanes.FEATURE, f"offer:{task['task_id']}:{epoch - 1}") if epoch else None
    awarded = award is not None and award.state in ("awarded", "fallback") and award.data.get("winner") == owner
    stolen = moved is not None and moved.state == "migrated" and moved.data["target"] == owner
    return str(owner) if awarded or stolen else None


def admit(store: TaskStore, task: dict[str, Any]) -> str | None:
    """Why a task must wait, or None. Budget errors propagate: an unreadable budget admits nothing."""
    return budget.admit(Plane(store), task) if _used(store) else None
