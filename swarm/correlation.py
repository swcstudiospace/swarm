"""Correlation context for a task row / process environment (Phase 6 consumer core).

Draft format (settled, do not invent a new one): ``correlation_id`` is an
opaque UUID string and a graph node id is a plain node id string such as
``n3``. Both share the identifier charset of ``swarm.runlog.ID_RE``:
letters/digits plus ``.``/``_``/``-``, at most 128 characters, starting
with an alphanumeric. Anything else is not an identifier here.

This module is dependency-free (it does not import ``swarm.runlog``) so
``runlog`` can validate through it lazily without an import cycle.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# Same charset as swarm.runlog.ID_RE ([A-Za-z0-9][A-Za-z0-9._-]{0,127}).
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

__all__ = ["CorrelationContext", "context_for_task", "context_from_env", "validate_id"]


def validate_id(value: object, what: str = "id") -> str | None:
    """Return `value` unchanged when it is a valid identifier, else ``None``.

    Empty (``None`` / ``""``), whitespace-containing, slash-containing,
    over-128-character, and non-string values all return ``None``; this
    never raises. `what` names the identifier for callers/diagnostics and
    does not affect validation.
    """
    _ = what
    if not isinstance(value, str) or not value:
        return None
    return value if _ID_RE.fullmatch(value) else None


@dataclass(frozen=True, eq=False)
class CorrelationContext:
    """The correlation ids carried for one task (either may be absent)."""

    correlation_id: str | None = None
    node_id: str | None = None

    @property
    def id_less(self) -> bool:
        """True when there is no correlation id to join records on."""
        return self.correlation_id is None

    # Mapping-style access, so callers may treat the context as the plain
    # {correlation_id, node_id, id_less} shape as well as by attribute.
    def __getitem__(self, key: str) -> Any:
        if key == "correlation_id":
            return self.correlation_id
        if key == "node_id":
            return self.node_id
        if key == "id_less":
            return self.id_less
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self) -> tuple[str, str, str]:
        return ("correlation_id", "node_id", "id_less")

    def items(self) -> tuple[tuple[str, Any], ...]:
        return tuple((key, self[key]) for key in self.keys())

    def values(self) -> tuple[Any, ...]:
        return tuple(self[key] for key in self.keys())

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.keys())

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CorrelationContext):
            return (self.correlation_id, self.node_id) == (other.correlation_id, other.node_id)
        if isinstance(other, Mapping):
            return dict(self.items()) == dict(other)
        return NotImplemented

    def __hash__(self) -> int:
        return hash((self.correlation_id, self.node_id))


def _row_get(row: object, key: str) -> object:
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[key]  # type: ignore[index]
    except Exception:  # noqa: BLE001 - a row without the key is simply id-less
        return None


def _notes_dict(value: object) -> dict[str, Any] | None:
    """A notes value (dict or JSON string) as a dict, or None; never raises."""
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None
    return None


def _node_id_from(row: object) -> str | None:
    for notes_key in ("notes_json", "notes"):
        notes = _notes_dict(_row_get(row, notes_key))
        if not notes:
            continue
        for key in ("node_id", "graph_node_id"):
            if key in notes:
                node_id = validate_id(notes.get(key), "node_id")
                if node_id is not None:
                    return node_id
    return None


def context_for_task(row: object) -> CorrelationContext:
    """Correlation context for a task row; invalid ids become ``None``.

    The correlation id comes from ``row['correlation_id']``; the node id
    from the row's notes (a dict or a JSON string, under ``notes`` or
    ``notes_json``), preferring ``node_id`` over ``graph_node_id``.
    Never raises, whatever shape `row` has.
    """
    if row is None:
        return CorrelationContext()
    try:
        correlation_id = validate_id(_row_get(row, "correlation_id"), "correlation_id")
    except Exception:  # noqa: BLE001 - context extraction must never break a caller
        correlation_id = None
    try:
        node_id = _node_id_from(row)
    except Exception:  # noqa: BLE001 - context extraction must never break a caller
        node_id = None
    return CorrelationContext(correlation_id=correlation_id, node_id=node_id)


def context_from_env(env: Mapping[str, str] | None = None) -> CorrelationContext:
    """Correlation context from ``SWARM_CORRELATION_ID`` / ``SWARM_NODE_ID``."""
    source: Mapping[str, str] = os.environ if env is None else env
    return CorrelationContext(
        correlation_id=validate_id(source.get("SWARM_CORRELATION_ID"), "correlation_id"),
        node_id=validate_id(source.get("SWARM_NODE_ID"), "node_id"),
    )
