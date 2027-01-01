"""Read-only Task Store helper for the control-plane read routes (U12).

This is the python-side half of ``GET /api/tasks`` and
``GET /api/tasks/:task_id/history``: the Elixir controller shells out to
``python3 -m swarm.task_read`` (see `.planning/phases/PHOENIX/U12/PLAN.md`
for the pinned seam, mirroring U16's `swarm.hitl_queue_answer`) so the
Task Store stays the single reader — no query engine reimplemented in
Elixir.

Semantics come from the existing store surface, unchanged and read-only:
the store is opened ``read_only=True`` (no schema, no migration, no file
creation beside the database), filters are exactly ``TaskStore.list``'s
``correlation_id``/``state``, ordering is ``list``'s (dag_depth,
created_at), and pagination slices that ordered result so pages partition
the filtered set. This module adds only parameter validation (typed
``E-INPUT``) and the ``total`` count.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

from .errors import ErrorCode, SwarmError
from .taskstore import TaskState, TaskStore

__all__ = ["list_tasks", "task_history", "DEFAULT_LIMIT", "MAX_LIMIT"]

DEFAULT_LIMIT = 50
MAX_LIMIT = 1000
_INT64_MAX = 2**63 - 1
_SCAN_BUDGET_S = 5.0
_STATES = frozenset(s.value for s in TaskState)


_INT64_MAX = 2**63 - 1
_INT_TEXT = re.compile(r"-?[0-9]+")


def _int_param(name: str, value: Any, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be an integer, got {value!r}")
    if isinstance(value, str):
        text = value.strip()
        # ASCII digits only: str.isdigit() also accepts non-ASCII digits
        # (e.g. superscripts) that int() then rejects with a bare
        # ValueError, and lstrip("-") would let "--5" through to int().
        if _INT_TEXT.fullmatch(text) is None:
            raise SwarmError(ErrorCode.E_INPUT, f"{name} must be an integer, got {value!r}")
        # Bound digit count before int(): CPython refuses str->int
        # conversions over 4300 digits with a bare ValueError, and any
        # value this long is outside the int64 range anyway.
        if len(text.lstrip("-")) > 18:
            raise SwarmError(ErrorCode.E_INPUT, f"{name} out of range")
        return int(text)
    if not -_INT64_MAX - 1 <= value <= _INT64_MAX:
        raise SwarmError(ErrorCode.E_INPUT, f"{name} out of range, got {value!r}")
    return int(value)


def _validate(*, correlation_id: Any, state: Any, limit: Any, offset: Any) -> tuple[str | None, str | None, int, int]:
    if correlation_id is not None:
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise SwarmError(ErrorCode.E_INPUT, f"correlation_id must be a non-empty string, got {correlation_id!r}")
        correlation_id = correlation_id.strip()
    if state is not None:
        if not isinstance(state, str) or state not in _STATES:
            raise SwarmError(ErrorCode.E_INPUT, f"state must be one of {sorted(_STATES)}, got {state!r}")
    lim = _int_param("limit", limit, default=DEFAULT_LIMIT)
    if not 1 <= lim <= MAX_LIMIT:
        raise SwarmError(ErrorCode.E_INPUT, f"limit must be between 1 and {MAX_LIMIT}, got {lim}")
    off = _int_param("offset", offset, default=0)
    if off < 0 or off > _INT64_MAX:
        raise SwarmError(ErrorCode.E_INPUT, f"offset must be between 0 and {_INT64_MAX}, got {off}")
    return correlation_id, state, lim, off


def _open(store_path: str | Path) -> TaskStore:
    try:
        return TaskStore(store_path, read_only=True)
    except sqlite3.Error as exc:  # absent / not-a-database file: connect_readonly raises sqlite3.Error
        raise SwarmError(ErrorCode.E_DEP, f"task store unavailable: {exc}") from exc


def list_tasks(
    store_path: str | Path,
    *,
    correlation_id: Any = None,
    state: Any = None,
    limit: Any = None,
    offset: Any = None,
) -> dict[str, Any]:
    """One filtered page: ``{"tasks", "total", "limit", "offset"}``.

    ``total`` is the full filtered count (before slicing); pages taken at
    successive offsets partition the ``TaskStore.list`` ordering.
    """
    correlation_id, state, lim, off = _validate(
        correlation_id=correlation_id, state=state, limit=limit, offset=offset)
    with _open(store_path) as store:
        # One deferred read transaction: count and page read the same snapshot,
        # so a concurrent write cannot make total disagree with the page.
        # Bounded scan: a progress-handler deadline aborts COUNT/LIST on a
        # large store instead of unbounded sort work per request.
        deadline = time.monotonic() + _SCAN_BUDGET_S
        store.conn.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 1000)
        begun = False
        try:
            store.conn.execute("BEGIN")
            begun = True
            total = store.count(correlation_id=correlation_id, state=state)
            rows = store.list(correlation_id=correlation_id, state=state, limit=lim, offset=off)
        except OverflowError as exc:
            raise SwarmError(ErrorCode.E_INPUT, "invalid integer parameter") from exc
        except sqlite3.Error as exc:
            raise SwarmError(ErrorCode.E_DEP, "task store unavailable") from exc
        finally:
            store.conn.set_progress_handler(None, 0)
            if begun:
                try:
                    store.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # no transaction / already rolled back: never mask the outcome
    return {"tasks": rows, "total": total, "limit": lim, "offset": off}


def task_history(store_path: str | Path, task_id: Any) -> dict[str, Any]:
    """``{"task_id", "history"}`` for one task; unknown task is typed ``E-INPUT``."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise SwarmError(ErrorCode.E_INPUT, f"task_id must be a non-empty string, got {task_id!r}")
    with _open(store_path) as store:
        store.get(task_id)  # typed refusal for unknown tasks; history alone would return []
        history = store.history(task_id)
    return {"task_id": task_id, "history": history}


_VALUE_OPTIONS = ("--store", "--correlation-id", "--state", "--limit", "--offset", "--task-id")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # noqa: D102 - typed E-INPUT instead of exit 2
        raise SwarmError(ErrorCode.E_INPUT, f"invalid arguments ({message})")


def _join_value_options(argv: list[str]) -> list[str]:
    """Rewrite `--opt value` pairs to `--opt=value` so dash-led values
    (``--limit --5``, ``--task-id --help``) reach validation as values
    instead of tripping argparse's option detection (exit 2)."""
    tokens = iter(argv)
    missing = object()  # unique sentinel: an actual None value token is consumed as --opt=None
    # An option takes the following token as its value; a trailing option has none and passes through.
    return [
        tok if tok not in _VALUE_OPTIONS or (value := next(tokens, missing)) is missing else f"{tok}={value}"
        for tok in tokens
    ]


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="swarm.task_read")
    parser.add_argument("--store", required=True, help="Task Store sqlite path (opened read-only)")
    parser.add_argument("--correlation-id", default=None)
    parser.add_argument("--state", default=None)
    parser.add_argument("--limit", default=None, help="1..1000 (validated in-module for typed E-INPUT)")
    parser.add_argument("--offset", default=None, help=">= 0 (validated in-module)")
    parser.add_argument("--task-id", default=None, help="when set, return this task's history instead of a list page")
    try:
        args = parser.parse_args(_join_value_options(list(argv) if argv is not None else sys.argv[1:]))
        result = (task_history(args.store, args.task_id) if args.task_id is not None else
                  list_tasks(args.store, correlation_id=args.correlation_id, state=args.state,
                             limit=args.limit, offset=args.offset))
    except SwarmError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except (ValueError, OverflowError):
        print(json.dumps({"error": "E-INPUT: invalid integer parameter"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
