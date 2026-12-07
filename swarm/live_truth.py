"""Live truth: the loop's real state, derived — never a fossil.

SP-8. `.swarm/live.json` was a fossil (pre-SW-9, frozen at plan time): readers
trusted a file nobody regenerated. This module derives the same
`swarm.live.v1` document `swarm.telemetry.derive_snapshot` builds from Task
Store rows + the events tail and canonicalises it. Truth is served
derive-on-read: `derive_live_truth_or_stale` / `read_truth` /
`cross_project_view` are pure reads (no writes on any request path).
The Task Store transition hook is NOT this module: it keeps
origin/main's `telemetry.refresh_live` write-effect, which the frozen
parity manifest (SW-1) declares for both engine legs and which is
therefore part of the parity contract, not a Python-only addition.

`regenerate` (alias `regenerate_live`) is the operator-triggered atomic
write: it derives the truth and writes `live.json` via a temp sibling +
`os.replace` (`swarm.atomic_file.write_text_atomic`), so a reader sees the
old or the new complete document, never a torn one.
Truth rules:

* **Derived, not remembered.** `seq` is a pure function of state
  (1 + transition count for the correlation) and `updated_wall` comes from
  the injected clock; no `pid`. Same state + same clock ⇒ identical bytes,
  so delete-`live.json` → regenerate is a byte-consistent round trip.
* **Stale is labelled, never live.** When derivation is unavailable (no
  Task Store, unreadable store, any derivation error) the answer is a
  minimal valid document flagged `stale: true` with `stale_reason` and
  `stale_at`; callers must not present it as live. The stale path never
  raises and never writes.
* **Scheduler-fresh wins.** A fresh scheduler-produced `live.json`
  (`producer == "scheduler"`, alive pid, within 3 heartbeats) is richer
  and is never clobbered by a derived write — same rule as
  `telemetry.refresh_live`.
* **Fail-open.** `regenerate` never raises; read paths never raise.

Cross-project (`cross_project_view`) answers one question across active
graphs — running, waiting with reasons + foreign attribution, blocked —
assembled from the Task Store grouped by correlation and explained by the
SW-9 `swarm.waiting` explainer and the `swarm.fabric` frontier surface.
It never reads `live.json` files and writes nothing.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from . import telemetry
from .atomic_file import write_text_atomic
from .clock import SYSTEM_CLOCK, Clock
from .paths import swarm_dir

log = logging.getLogger("swarm.live_truth")

LIVE_FILE = "live.json"


def canonical_bytes(doc: dict[str, Any]) -> bytes:
    """The canonical byte form of a live document (sorted keys, compact)."""
    return (json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _transition_count(db: Path, corr: str | None, conn: sqlite3.Connection | None) -> int:
    """Transition rows for `corr` (all rows when `corr` is None); 0 when unreadable."""
    own = conn is None
    try:
        if conn is None:
            if not db.exists():
                return 0
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
            conn.execute("PRAGMA query_only=ON")
        try:
            if corr is None:
                row = conn.execute("SELECT COUNT(*) FROM transitions").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM transitions WHERE task_id IN "
                    "(SELECT task_id FROM tasks WHERE correlation_id=?)",
                    (corr,),
                ).fetchone()
        finally:
            if own:
                conn.close()
        return int(row[0]) if row is not None else 0
    except Exception:  # noqa: BLE001 - seq is a hint; an unreadable count must not kill the truth
        return 0


def _resolve_paths(
    root: str | Path | None, db_path: str | Path | None
) -> tuple[Path, Path]:
    """(state_dir, tasks.db) for a root/db_path pair (db_path wins)."""
    if db_path is not None:
        db = Path(db_path).resolve()
        return db.parent, db
    sdir = swarm_dir(root)
    return sdir, sdir / "tasks.db"


def derive_live_truth(
    root: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    correlation_id: str | None = None,
    clock: Clock = SYSTEM_CLOCK,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """The truthful `swarm.live.v1` document for the loop's real state.

    Raises on an unreadable/missing store or a failed derivation — callers
    that must never fail use `derive_live_truth_or_stale`.
    """
    _sdir, db = _resolve_paths(root, db_path)
    if not db.exists():
        raise FileNotFoundError(f"task store not found: {db}")
    doc = telemetry.derive_snapshot(
        root, clock=clock, db_path=db_path, correlation_id=correlation_id, conn=conn
    )
    corr = doc.get("correlation_id")
    doc["seq"] = 1 + _transition_count(db, corr if isinstance(corr, str) else None, conn)
    doc["producer"] = "derived"
    doc["stale"] = False
    doc["stale_reason"] = None
    doc["derived_at"] = clock.wall()
    return doc


def stale_live_doc(reason: str, *, correlation_id: str | None = None, clock: Clock = SYSTEM_CLOCK) -> dict[str, Any]:
    """A minimal valid `swarm.live.v1` document, labelled stale (never live)."""
    now = clock.wall()
    return {
        "schema": telemetry.LIVE_SCHEMA,
        "correlation_id": correlation_id,
        "seq": 0,
        "updated_wall": now,
        "producer": "derived",
        "stale": True,
        "stale_reason": reason,
        "stale_at": now,
        "swarm": {
            "state": "idle",
            "elapsed_s": 0.0,
            "max_parallel": telemetry._env_int("SWARM_MAX_PARALLEL", telemetry.DEFAULT_MAX_PARALLEL),
            "effective_parallel": telemetry._env_int("SWARM_MAX_PARALLEL", telemetry.DEFAULT_MAX_PARALLEL),
            "running": 0,
            "queued": 0,
            "waiting": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "timed_out": 0,
            "stalled": 0,
            "degraded": None,
        },
        "runs": [],
    }


def derive_live_truth_or_stale(
    root: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    correlation_id: str | None = None,
    clock: Clock = SYSTEM_CLOCK,
    conn: sqlite3.Connection | None = None,
) -> tuple[dict[str, Any], bool, str | None]:
    """`(doc, stale, reason)`: the derived document, or a stale-labelled one.

    Pure read: writes nothing, on any path. Never raises — including when
    building the stale document with the caller's clock fails (the stale
    document is then rebuilt with the system clock). `stale=False` means
    the document is the loop's real state as of `derived_at`; `stale=True`
    means derivation was unavailable and the document is an empty,
    labelled placeholder.
    """
    try:
        return derive_live_truth(
            root, db_path=db_path, correlation_id=correlation_id, clock=clock, conn=conn
        ), False, None
    except Exception as exc:  # noqa: BLE001 - the stale label is the honest answer
        try:
            return stale_live_doc(f"{type(exc).__name__}: {exc}", correlation_id=correlation_id, clock=clock), True, str(exc)
        except Exception:  # noqa: BLE001 - steel-man: a broken caller clock must not raise out of a read
            return stale_live_doc(f"{type(exc).__name__}: {exc}", correlation_id=correlation_id, clock=SYSTEM_CLOCK), True, str(exc)


def regenerate(
    root: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    correlation_id: str | None = None,
    clock: Clock = SYSTEM_CLOCK,
    conn: sqlite3.Connection | None = None,
) -> tuple[dict[str, Any], bool]:
    """Operator-triggered atomic write of `live.json` from derived truth. `(doc, wrote)`.

    This is the ONLY write in this module, and it is never called from a
    request/read path or from the Task Store transition hook (that hook
    refreshes via `telemetry.refresh_live`, the frozen SW-1 effect; this
    function is the operator/scheduler-triggered canonical write).
    Call it explicitly (operator / scheduler refresh) when a materialised
    `live.json` is wanted; readers otherwise derive on read.
    Fail-open: any error returns the stale-labelled document and `False`.
    A fresh scheduler document is never clobbered (returns the derived
    document and `False`); the file keeps the scheduler's richer content.
    The write itself is `write_text_atomic` (temp sibling + `os.replace`).
    """
    doc, stale, _reason = derive_live_truth_or_stale(
        root, db_path=db_path, correlation_id=correlation_id, clock=clock, conn=conn
    )
    if stale:
        return doc, False
    try:
        sdir, _db = _resolve_paths(root, db_path)
        target = sdir / LIVE_FILE
        prior = telemetry.read_live(root) if db_path is None else telemetry._read_live_at(target)
        if telemetry._producer_fresh(prior, clock.wall(), owned_here=False):
            return doc, False  # a live scheduler owns this file; its document is richer
        sdir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(target, canonical_bytes(doc).decode("utf-8"))
        return doc, True
    except Exception:  # noqa: BLE001 - operator path: a projection must never break its caller
        log.warning("regenerate failed", exc_info=True)
        return doc, False


# Back-compat alias: the pre-parity name for the operator-triggered write.
regenerate_live = regenerate


def read_truth(
    root: str | Path | None = None,
    *,
    correlation_id: str | None = None,
    clock: Clock = SYSTEM_CLOCK,
) -> tuple[dict[str, Any], str, bool]:
    """`(doc, source, stale)` for readers: fresh `live.json`, else re-derived.

    Pure read: writes nothing, on any path, and never raises — a malformed
    or unreadable `live.json` falls through to derivation (and then to the
    stale label), never out of this function.
    `source` is `"live.json"` (a fresh file), `"task-store"` (derived now)
    or `"stale"` (derivation unavailable; the document is labelled stale
    and must not be presented as live). No elapsed extrapolation — the
    consumer (the bar/CLI) owns that.
    """
    try:
        doc = telemetry.read_live(root)
    except Exception:  # noqa: BLE001 - an unreadable file is not a fresh file; derive instead
        doc = None
    if doc is not None and (correlation_id is None or doc.get("correlation_id") == correlation_id):
        try:
            age = max(0.0, clock.wall() - float(doc["updated_wall"]))
        except Exception:  # noqa: BLE001 - malformed fresh file: fall through to derivation
            age = None
        if age is not None and age <= 3 * telemetry.heartbeat_default():
            return doc, "live.json", False
    derived, stale, _reason = derive_live_truth_or_stale(root, correlation_id=correlation_id, clock=clock)
    return derived, ("stale" if stale else "task-store"), stale


# ---- cross-project ---------------------------------------------------------

_RUNNING_STATES = frozenset({"CLAIMED", "IN_PROGRESS"})
_DEP_WAITING_STATES = frozenset({"CREATED", "VALIDATED", "PLANNED", "RETRY"})


def _graph_entry(
    corr: str,
    tasks: list[dict[str, Any]],
    *,
    now_s: float,
    ready_ids: list[str],
) -> dict[str, Any]:
    """One cross-project graph entry, explained by waiting + fabric."""
    from . import waiting as waiting_mod
    from .taskstore import SATISFIED_STATES

    state_of = {t["task_id"]: t["state"] for t in tasks}
    waiting_rows = waiting_mod.explain_waiting(tasks, now_s=now_s)
    blocked: list[dict[str, Any]] = []
    for t in tasks:
        deps = t.get("depends_on") or []
        unmet = [d for d in deps if state_of.get(d) not in SATISFIED_STATES]
        if t["state"] == "BLOCKED":
            blocked.append({"task_id": t["task_id"], "state": t["state"], "unmet_deps": unmet})
        elif t["state"] in _DEP_WAITING_STATES and unmet:
            blocked.append({"task_id": t["task_id"], "state": t["state"], "unmet_deps": unmet})
    try:
        from . import fabric

        fabric_verdict = fabric.check_frontier(corr, ready_ids)
    except Exception:  # noqa: BLE001 - fabric is advisory; absence is named, never fatal
        fabric_verdict = {"status": "fabric-absent"}
    foreign = [
        {"task_id": w["task_id"], "kind": w["kind"], "project": w["project"], "foreign_state": w.get("foreign_state")}
        for w in waiting_rows
        if w.get("kind") in ("foreign", "realm", "bus", "plane")
    ]
    return {
        "correlation_id": corr,
        "running": sorted(t["task_id"] for t in tasks if t["state"] in _RUNNING_STATES),
        "waiting": waiting_rows,
        "foreign": foreign,
        "blocked": blocked,
        "ready": ready_ids,
        "counts": _counts_of(tasks),
        "fabric": fabric_verdict,
    }


def _counts_of(tasks: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t["state"]] = counts.get(t["state"], 0) + 1
    return counts


def cross_project_view(
    root: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    clock: Clock = SYSTEM_CLOCK,
) -> dict[str, Any]:
    """One answer across active graphs: running, waiting (+reasons), blocked.

    Pure read: writes nothing. Assembled from the Task Store (opened
    read-only) grouped by correlation, explained by `swarm.waiting`
    (SW-9 foreign attribution) and `swarm.fabric` frontier verdicts —
    never from `live.json` files. Machine-parseable; the `summary`
    lines are the human view. Never raises: a missing store yields an
    empty, stale-labelled answer.
    """
    try:
        now = clock.wall()
    except Exception:  # noqa: BLE001 - a broken clock must not raise out of a read
        now = 0.0
    try:
        from .taskstore import TaskStore

        _sdir, db = _resolve_paths(root, db_path)
        if not db.exists():
            raise FileNotFoundError(f"task store not found: {db}")
        store = TaskStore(db, read_only=True)
        try:
            all_tasks = store.list()
            by_corr: dict[str, list[dict[str, Any]]] = {}
            for t in all_tasks:
                by_corr.setdefault(t["correlation_id"], []).append(t)
            graphs = []
            for corr in sorted(by_corr):
                try:
                    ready_ids = [r["task_id"] for r in store.ready(corr)]
                except Exception:  # noqa: BLE001 - ready is advisory per graph
                    ready_ids = []
                graphs.append(_graph_entry(corr, by_corr[corr], now_s=now, ready_ids=sorted(ready_ids)))
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001 - the stale label is the honest answer
        return {
            "status": "ok",
            "stale": True,
            "stale_reason": f"{type(exc).__name__}: {exc}",
            "derived_at": now,
            "graphs": [],
            "summary": "cross-project: stale (no task store)",
        }
    lines = []
    for g in graphs:
        w = ",".join(f"{r['task_id']}:{r['kind']}/{r['project']}" for r in g["waiting"]) or "none"
        lines.append(
            f"graph {g['correlation_id']}: running={len(g['running'])} waiting=[{w}] "
            f"blocked={len(g['blocked'])} fabric={g['fabric'].get('status', 'absent')}"
        )
    return {
        "status": "ok",
        "stale": False,
        "stale_reason": None,
        "derived_at": now,
        "graphs": graphs,
        "summary": "\n".join(lines) if lines else "no graphs",
    }
