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
from typing import Any

from .errors import ErrorCode, SwarmError
from .taskstore import TaskState, TaskStore

__all__ = ["list_tasks", "task_history", "DEFAULT_LIMIT", "MAX_LIMIT"]

DEFAULT_LIMIT = 50
MAX_LIMIT = 1000
_INT64_MAX = 2**63 - 1
_SCAN_BUDGET_S = 5.0
_STATES = frozenset(s.value for s in TaskState)


def _int_param(name: str, value: Any, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be an integer, got {value!r}")
    if isinstance(value, str):
        text = value.strip()
        # ASCII-only: str.isdigit() accepts '--5' prefixes after lstrip('-') and
        # Unicode digits (e.g. superscript two) that int() then rejects.
        if not re.fullmatch(r"-?[0-9]+", text) or len(text.lstrip("-")) > 18:
            raise SwarmError(ErrorCode.E_INPUT, f"{name} must be an integer, got {value!r}")
        return int(text)
    if value > _INT64_MAX or value < -_INT64_MAX - 1:
        raise SwarmError(ErrorCode.E_INPUT, f"{name} is out of range, got {value!r}")
    return value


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
        # Generic message: the path/sqlite detail must not reach API clients.
        raise SwarmError(ErrorCode.E_DEP, "task store unavailable") from exc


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
        aborted = []
        def _progress() -> int:
            if time.monotonic() > deadline:
                aborted.append(True)
                return 1
            return 0
        store.conn.set_progress_handler(_progress, 1000)
        begun = False
        rows: list[Any] = []
        total = 0
        try:
            store.conn.execute("BEGIN")
            begun = True
            total = store.count(correlation_id=correlation_id, state=state)
            rows = store.list(correlation_id=correlation_id, state=state, limit=lim, offset=off)
        except OverflowError as exc:
            raise SwarmError(ErrorCode.E_INPUT, "invalid integer parameter") from exc
        except sqlite3.OperationalError as exc:
            if aborted or time.monotonic() > deadline:
                raise SwarmError(ErrorCode.E_TIMEOUT, "task store scan budget exceeded") from exc
            raise SwarmError(ErrorCode.E_DEP, "task store unavailable") from exc
        except sqlite3.Error as exc:
            raise SwarmError(ErrorCode.E_DEP, "task store unavailable") from exc
        finally:
            # F-33: roll back before clearing the handler, with a rollback() fallback,
            # so an aborted scan never leaves an inherited open transaction.
            if begun or store.conn.in_transaction:
                try:
                    store.conn.execute("ROLLBACK")
                except Exception:
                    try: store.conn.rollback()
                    except Exception: pass
            store.conn.set_progress_handler(None, 0)
    return {"tasks": rows, "total": total, "limit": lim, "offset": off}


def task_history(store_path: str | Path, task_id: Any) -> dict[str, Any]:
    """``{"task_id", "history"}`` for one task; unknown task is typed ``E-INPUT``."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise SwarmError(ErrorCode.E_INPUT, f"task_id must be a non-empty string, got {task_id!r}")
    with _open(store_path) as store:
        store.get(task_id)  # typed refusal for unknown tasks; history alone would return []
        history = store.history(task_id)
    return {"task_id": task_id, "history": history}


_VALUE_OPTS = frozenset({"--store", "--correlation-id", "--state", "--limit", "--offset", "--task-id"})


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: D102 - typed E-INPUT instead of exit 2
        raise SwarmError(ErrorCode.E_INPUT, f"invalid arguments ({message})")


def _normalize_argv(argv: list[str]) -> list[str]:
    # Merge separate-token values into '--opt=value' so values starting with
    # '--' (e.g. '--limit --5', '--task-id --help') reach validation as values
    # instead of being consumed by argparse as new options.
    out: list[str] = []
    i = 0
    after_terminator = False
    while i < len(argv):
        tok = argv[i]
        if after_terminator:
            out.append(tok); i += 1; continue
        if tok == "--":
            after_terminator = True; out.append(tok); i += 1; continue
        if tok in _VALUE_OPTS:
            nxt = argv[i + 1] if i + 1 < len(argv) else None
            # Missing value when the next token is another option (known or
            # option-like), "--", or absent; only plain values and negative
            # numbers ("--5") are merged as values. Never swallow a following
            # --task-id/--store (or any --opt) pair as this option's value.
            # F-34: only a *known* option (or --/help/absent) means missing value;
            # any other dash-leading token (--5, --1abc) is the intended literal value.
            if (nxt is None or nxt == "--" or nxt in ("-h", "--help")
                    or nxt.split("=", 1)[0] in _VALUE_OPTS):
                raise SwarmError(ErrorCode.E_INPUT, f"{tok} requires a value")
            out.append(f"{tok}={argv[i + 1]}")
            i += 2
        else:
            out.append(tok); i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="swarm.task_read")
    parser.add_argument("--store", required=True, help="Task Store sqlite path (opened read-only)")
    parser.add_argument("--correlation-id", default=None)
    parser.add_argument("--state", default=None)
    parser.add_argument("--limit", default=None, help="1..1000 (validated in-module for typed E-INPUT)")
    parser.add_argument("--offset", default=None, help=">= 0 (validated in-module)")
    parser.add_argument("--task-id", default=None, help="when set, return this task's history instead of a list page")
    try:
        args = parser.parse_args(_normalize_argv(list(sys.argv[1:]) if argv is None else list(argv)))
        result = (task_history(args.store, args.task_id) if args.task_id is not None else
                  list_tasks(args.store, correlation_id=args.correlation_id, state=args.state,
                             limit=args.limit, offset=args.offset))
    except SwarmError as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    except ValueError:
        print(json.dumps({"error": "E-INPUT: invalid integer parameter"}))
        return 1
    except OverflowError:
        print(json.dumps({"error": "E-INPUT: invalid integer parameter"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
