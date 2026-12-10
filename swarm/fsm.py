"""Minimal table-driven FSM guard for plugin reuse.

Companion to — never a replacement for — the authoritative tables
``swarm.taskstore.LEGAL_TRANSITIONS`` (task lifecycle) and
``swarm.lifecycle.TRANSITIONS`` (run lifecycle). Plugins reuse this
pattern with their own table instead of branching on state-name strings.

Initial/terminal convention: entry is creation, not a transition — the
initial state has no incoming edge in the table. A state whose entry maps
to an empty collection has no outgoing edges and is terminal: terminal
states are never re-exited, and retry is a fresh entry at the initial
state, never a backwards transition.

Restart persistence: persist the ``(state, table-version)`` pair on every
transition. On restart, reload the persisted state and re-derive readiness
from the table pinned by ``table-version`` — never assume the current
code's table still matches. In-flight (non-terminal, non-persisted) work
re-enters at the persisted state; terminal states are never re-emitted.

Invalid-transition fail-closed rule: any ``(frm, to)`` pair not listed in
the table — including pairs naming an unknown state — is refused with no
state change. :func:`allowed` returns ``False``; :func:`require_legal`
raises :exc:`ValueError`.

Playbook: poteto-mode ``investigation``
(``skills/poteto-mode/playbooks/investigation.md``) — see the decision
matrix and reuse draft in ``.planning/graph-module/OMP-FSM-GRAPH.md``.

Pure stdlib, no repo imports: importing this module has no side effects.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

__all__ = ["TransitionTable", "allowed", "require_legal", "is_terminal"]

#: State -> allowed successor states. Each state maps to a (possibly empty)
#: collection; an empty collection means terminal (no outgoing edges).
TransitionTable = Mapping[Any, Collection[Any]]


def allowed(table: TransitionTable, frm: Any, to: Any) -> bool:
    """Return True iff ``to`` is a listed successor of ``frm``.

    Unknown ``frm`` (or ``to``) fails closed: returns False, never raises.
    """
    targets = table.get(frm)
    if targets is None:
        return False
    return to in targets


def require_legal(table: TransitionTable, frm: Any, to: Any, *, what: str = "transition") -> None:
    """Return None if the transition is legal, else raise ValueError.

    The error message names from/to/allowed so the caller can act on it,
    e.g. ``illegal transition: from='queued' to='running'
    allowed=['cancelled', 'ready']``. Unknown states fail closed (raise),
    with ``allowed=[]`` when ``frm`` itself is unknown.
    """
    if allowed(table, frm, to):
        return
    targets = table.get(frm)
    legal = sorted(targets) if targets is not None else []
    raise ValueError(f"illegal {what}: from={frm!r} to={to!r} allowed={legal!r}")


def is_terminal(table: TransitionTable, state: Any) -> bool:
    """Return True iff ``state`` has no outgoing edges.

    Terminal states are never re-exited. Unknown states fail closed and
    report True (no known exits: do not dispatch further work).
    """
    targets = table.get(state)
    if targets is None:
        return True
    return len(targets) == 0
