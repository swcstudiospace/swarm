"""Compiled-plan vs ledger diff (X9 plan compilation).

Compares one compilation record from :mod:`swarm.graph_compiler`
(``compile_graph`` / ``compile_plan_md``: ``nodes``, ``waves``, ``digest``)
against live task rows read via :mod:`swarm.taskstore` (``get`` / ``list``;
each row carries ``notes_json`` with the ``gsd_step`` binding marked by
:mod:`swarm.gsd_bind`, plus the ``rework_evidence`` list that
``TaskStore.transition(CHANGES_REQUESTED)`` stashes per rework loop).

Pure function, no I/O, no store writes.
"""

from __future__ import annotations

from typing import Any, Mapping

__all__ = ["diff_compiled_vs_actual"]

#: States that count as DONE for the "skipped" check.
_DONE_STATES = frozenset({"DONE", "APPROVED"})

#: Row keys that may carry an explicit step binding (mirrors the
#: ``gsd_step`` / ``step_id`` / ``step`` lookup in ``swarm.gsd_bind``).
_STEP_FIELDS = ("gsd_step", "step_id", "step")

#: Row keys that may carry an attached transition history when the caller
#: joins ``TaskStore.history`` onto the row (history rows use
#: ``from_state`` / ``to_state``; feed-shaped records use ``from`` / ``to``).
_HISTORY_KEYS = ("history", "transitions")


def _notes_of(row: Mapping[str, Any]) -> dict[str, Any]:
    notes = row.get("notes_json")
    return notes if isinstance(notes, dict) else {}


def _row_task_id(row: Mapping[str, Any]) -> str:
    tid = row.get("task_id", row.get("id"))
    return str(tid) if tid is not None else ""


def _bound_node(row: Mapping[str, Any], compiled: set[str]) -> str | None:
    """The compiled node a unit belongs to, or None when it has none.

    Prefers the explicit ``gsd_step`` binding (``notes_json`` first, then
    the task-level fields, mirroring ``swarm.gsd_bind``); falls back to the
    task id itself when it names a compiled node.
    """
    notes = _notes_of(row)
    step = notes.get("gsd_step")
    if not (isinstance(step, str) and step):
        step = None
        for field in _STEP_FIELDS:
            value = row.get(field)
            if isinstance(value, str) and value:
                step = value
                break
    if isinstance(step, str) and step:
        return step if step in compiled else None
    tid = _row_task_id(row)
    return tid if tid in compiled else None


def _history_of(row: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in _HISTORY_KEYS:
        entries = row.get(key)
        if isinstance(entries, list) and all(isinstance(e, Mapping) for e in entries):
            return list(entries)
    return []


def _entry_to(entry: Mapping[str, Any]) -> str | None:
    for key in ("to_state", "to", "state"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _entry_from(entry: Mapping[str, Any]) -> str | None:
    for key in ("from_state", "from"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _entry_ts(entry: Mapping[str, Any]) -> float | None:
    ts = entry.get("ts")
    return float(ts) if isinstance(ts, (int, float)) else None


def _ever_done(row: Mapping[str, Any]) -> bool:
    """True when the unit reached DONE at any point (not just now)."""
    if row.get("state") in _DONE_STATES:
        return True
    return any(_entry_to(e) in _DONE_STATES for e in _history_of(row))


def _has_rework(row: Mapping[str, Any]) -> bool:
    """True when the unit carries rework / DONE-then-reopen evidence.

    Uses the ``notes.rework_evidence`` convention written by
    ``TaskStore.transition`` (one stashed ``{result, meta}`` entry per
    rework loop), the ``rework_loops`` counter, and — when the caller
    attached a transition history — DONE-then-reopen transitions.
    """
    notes = _notes_of(row)
    evidence = notes.get("rework_evidence")
    if isinstance(evidence, list) and evidence:
        return True
    if isinstance(row.get("rework_loops"), (int, float)) and row["rework_loops"] > 0:
        return True
    history = _history_of(row)
    if not history:
        return False
    targets = [_entry_to(e) for e in history]
    if "CHANGES_REQUESTED" in targets:
        return True
    done_seen = False
    for entry in history:
        to_state = _entry_to(entry)
        if to_state in _DONE_STATES:
            if done_seen:
                return True  # DONE more than once
            done_seen = True
        elif done_seen and _entry_from(entry) in _DONE_STATES:
            return True  # transitioned away from DONE: reopen
    return False


def _done_ts(row: Mapping[str, Any]) -> float | None:
    """Completion timestamp: latest DONE entry, else ``updated_at`` if DONE now."""
    latest: float | None = None
    for entry in _history_of(row):
        if _entry_to(entry) in _DONE_STATES:
            ts = _entry_ts(entry)
            if ts is not None and (latest is None or ts > latest):
                latest = ts
    if latest is not None:
        return latest
    if row.get("state") in _DONE_STATES:
        updated = row.get("updated_at")
        if isinstance(updated, (int, float)):
            return float(updated)
    return None


def diff_compiled_vs_actual(
    compilation_record: Mapping[str, Any],
    task_rows: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
) -> dict[str, Any]:
    """Diff one compilation record against live task rows.

    Returns ``added_mid_run`` (unit task ids with no compiled node),
    ``skipped`` (compiled nodes with no unit or with units that never
    reached DONE), ``looped_back`` (unit task ids with rework evidence or
    DONE-then-reopen transitions), and ``wave_changes`` (actual completion
    order inversions against the compiled waves: pairs where a later-wave
    node completed strictly before an earlier-wave node).
    """
    nodes = [str(n) for n in (compilation_record.get("nodes") or [])]
    compiled = set(nodes)
    waves = [list(w) for w in (compilation_record.get("waves") or [])]
    wave_of = {node: i for i, wave in enumerate(waves) for node in wave}

    by_node: dict[str, list[Mapping[str, Any]]] = {node: [] for node in nodes}
    added_mid_run: list[str] = []
    for row in task_rows:
        if not isinstance(row, Mapping):
            continue
        node = _bound_node(row, compiled)
        if node is None:
            added_mid_run.append(_row_task_id(row))
        else:
            by_node[node].append(row)

    skipped = [
        node
        for node in nodes
        if not by_node[node] or not any(_ever_done(r) for r in by_node[node])
    ]

    looped_back = sorted(
        {_row_task_id(r) for rows in by_node.values() for r in rows if _has_rework(r)}
        | {
            _row_task_id(r)
            for r in task_rows
            if isinstance(r, Mapping)
            and _bound_node(r, compiled) is None
            and _has_rework(r)
        }
    )

    # Earliest completion per compiled node (one point per node keeps the
    # order comparison deterministic when several units bind to one node).
    # Nodes with no usable timestamp never enter ``completed``: they sort
    # after every timestamped node and produce no pairs (never crash).
    completed: dict[str, float] = {}
    for node, rows in by_node.items():
        maybe_stamps: list[float | None] = [_done_ts(r) for r in rows]
        stamps: list[float] = [ts for ts in maybe_stamps if ts is not None]
        if stamps:
            completed[node] = min(stamps)

    wave_changes: list[dict[str, Any]] = []
    # Chronological completion order: the earliest-completing node comes
    # first, so ``first_completed`` is the node that actually finished
    # first. Nodes without a usable timestamp sort last and are skipped.
    ordered_nodes = sorted(
        nodes, key=lambda n: (completed[n] if n in completed else float("inf"), n)
    )
    done_nodes = [n for n in ordered_nodes if n in completed]
    for i, earlier in enumerate(done_nodes):
        for later in done_nodes[i + 1 :]:
            if completed[later] <= completed[earlier]:
                continue  # tie: completion order is ambiguous, not a change
            if wave_of.get(earlier, 0) > wave_of.get(later, 0):
                wave_changes.append(
                    {
                        "first_completed": earlier,
                        "then_completed": later,
                        "first_wave": wave_of.get(earlier),
                        "then_wave": wave_of.get(later),
                    }
                )
    wave_changes.sort(
        key=lambda c: (
            completed[str(c["first_completed"])],
            completed[str(c["then_completed"])],
            str(c["first_completed"]),
            str(c["then_completed"]),
        )
    )

    return {
        "graph_id": compilation_record.get("graph_id"),
        "digest": compilation_record.get("digest"),
        "compiled_nodes": nodes,
        "compiled_waves": waves,
        "added_mid_run": sorted(added_mid_run),
        "skipped": skipped,
        "looped_back": looped_back,
        "wave_changes": wave_changes,
    }
