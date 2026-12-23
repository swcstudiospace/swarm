"""State/Idempotency Store for hook triggers, swarm run state (PENDING/FIRED etc per n5/n7).
Boring extraction + extension from taskstore + runlog facts. Single-writer tx, atomic check-set.
Extended n6 for full states LOADING IN_PROGRESS COMPLETED FAILED EMPTY ERROR in SwarmStateStore, separate audit logs for lifecycle/identities, gsd-autonomous workflowz ultrathink orchestrate OMP session visibility.
"""

from __future__ import annotations
import json
import logging
import os
import sqlite3
import threading
import time
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from collections.abc import Iterator

from .atomic_file import write_text_atomic
from .paths import append_text, swarm_dir


def _db_path(root: str | Path | None) -> Path:
    return swarm_dir(root, create=True) / "tasks.db"


def claude_state_dir(default: Path) -> Path:
    """Directory of the .claude projection. SWARM_CLAUDE_STATE_DIR replaces it (read per call); empty means unset."""
    override = os.environ.get("SWARM_CLAUDE_STATE_DIR")
    return Path(override) if override else default


def gsd_state_path() -> Path | None:
    """GSD STATE.md mirror target. Off unless SWARM_GSD_STATE_FILE names a file: unset and empty both mean off."""
    override = os.environ.get("SWARM_GSD_STATE_FILE")
    return Path(override) if override else None


_LOG = logging.getLogger(__name__)

#: Sentinel for "argument absent", distinct from an explicit None (record()).
_ABSENT = object()

#: U36 fossil surface: the persisted swarm-state.json projection. Its canonical
#: writer (observability.build_swarm_state) already derives swarm_state+progress
#: from TaskStore rows and then persists them here, so the file is a projection
#: of derivable state, not a source. SWARM_STATE_SOURCE selects the read path
#: behind SwarmStateStore.get(): "derived" (forward migration) or "legacy"
#: (rollback; the default until HITL-14 confirms the flip). Read per call, like
#: SWARM_CLAUDE_STATE_DIR above. No stored data is deleted by either mode.
def state_source() -> str:
    return "derived" if os.environ.get("SWARM_STATE_SOURCE") == "derived" else "legacy"


_FOSSIL_WRITE_DEPRECATIONS = 0
_FOSSIL_WRITE_LOCK = threading.Lock()


def fossil_write_deprecations() -> int:
    """Number of deprecated fossil writes signalled in derived mode (U36)."""
    with _FOSSIL_WRITE_LOCK:
        return _FOSSIL_WRITE_DEPRECATIONS


def _note_fossil_write_deprecation() -> None:
    global _FOSSIL_WRITE_DEPRECATIONS
    msg = ("swarm-state.json fossil write path deprecated (U36): reads derive from "
           "the Task Store under SWARM_STATE_SOURCE=derived; the write still "
           "functions for legacy readers")
    _LOG.warning(msg)
    # Increment before warn(): a warnings-as-errors filter turns warn() into
    # an exception, and the signal must still be counted.
    with _FOSSIL_WRITE_LOCK:
        _FOSSIL_WRITE_DEPRECATIONS += 1
    warnings.warn(msg, DeprecationWarning, stacklevel=3)


def derive_swarm_state(root: str | Path | None = None, *, corr: str | None = None) -> dict[str, Any]:
    """Derived swarm-state view from TaskStore rows only (U36 forward path).

    The mapping is verbatim observability.build_swarm_state's derivation:
    EMPTY with no tasks, COMPLETED when every task is DONE/APPROVED,
    PARTIAL_FAILURE/ERROR on FAILED/ESCALATED, else IN_PROGRESS; an unreadable
    Task Store is ERROR. Lazy TaskStore import (observability's pattern) avoids
    the taskstore -> envelope -> state_store cycle.

    ``corr=None`` (the default) and ``corr=''`` are both fail-closed
    no-scope: they name no correlation, so they derive an EMPTY
    zero-progress view and never aggregate over any rows (a global
    aggregate persisted to the single fossil would clobber a real
    correlation's projection, and a no-corr parity check must not
    certify a view get() would not return). A caller propagating a
    missing correlation as '' therefore cannot obtain COMPLETED from
    rows seeded under ''. Callers that need a scope pass a non-empty
    correlation explicitly; get() with no corr resolves to the fossil's
    own non-empty correlation before deriving (see SwarmStateStore.get).
    """
    done = total = active = 0
    if corr is None or corr == "":
        return {
            "version": "1.0",
            "correlation_id": corr,
            "swarm_state": "EMPTY",
            "progress": {"done": 0, "total": 0, "active": 0},
        }
    try:
        from .taskstore import TaskStore

        # Hold the instance before __init__ runs so a construction that opens
        # a connection and then fails (schema/migration) can still be closed;
        # a bare TaskStore(root=root) would leak that partial connection.
        ts = TaskStore.__new__(TaskStore)
        try:
            ts.__init__(root=root)
        except Exception:
            conn = getattr(ts, "conn", None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - best-effort cleanup of a partial open
                    pass
            raise
        try:
            # Strict equality for a named scope: rows with a
            # missing/NULL/other correlation must not count toward
            # `corr`, even if a list implementation returns them
            # (TaskStore.list treats '' as unfiltered). No-scope
            # (None/'') returned fail-closed above and never reaches
            # the store.
            try:
                listed = ts.list(correlation_id=corr)
            except TypeError:
                listed = ts.list()
            tasks = [t for t in listed if t.get("correlation_id") == corr]
        finally:
            try:
                ts.close()
            except Exception:  # noqa: BLE001 - a failed close must not discard/mask the read
                pass
    except Exception:  # noqa: BLE001 - an unreadable Task Store is ERROR, never derived from events
        state = "ERROR"
    else:
        total = len(tasks)
        done = sum(1 for t in tasks if t.get("state") in ("DONE", "APPROVED"))
        failures = sum(1 for t in tasks if t.get("state") in ("FAILED", "ESCALATED"))
        active = sum(1 for t in tasks if t.get("state") in ("PENDING", "RUNNING", "IN_PROGRESS"))
        if total == 0:
            state = "EMPTY"
        elif done == total:
            state = "COMPLETED"
        elif failures > 0:
            state = "PARTIAL_FAILURE" if done > 0 else "ERROR"
        else:
            state = "IN_PROGRESS"
    return {
        "version": "1.0",
        "correlation_id": corr,
        "swarm_state": state,
        "progress": {"done": done, "total": total, "active": active},
    }


_PARITY_KEYS = ("swarm_state", "correlation_id", "progress")

#: Fossil keys that encode state/provenance for the fossil's correlation.
#: A read for a different correlation never inherits these from the fossil
#: (the derived/requested view wins). consolidated_metrics/per_id_partial
#: encode the fossil correlation's progress/completion and per-subagent
#: state (written by observability.build_swarm_state), so they are state
#: keys too: dropped on mismatched reads, and recomputed/dropped on
#: matched reads (see SwarmStateStore.get).
_FOSSIL_STATE_KEYS = frozenset({
    "version", "correlation_id", "swarm_state", "progress", "updated_at",
    "derived_state", "derived_progress", "state_divergence",
    "consolidated_metrics", "per_id_partial", "error_partial", "error_agg",
})


def _consolidated_metrics(derived: dict[str, Any]) -> dict[str, Any]:
    """consolidated_metrics recomputed from a derived view, mirroring
    observability.build_swarm_state's formula over derived progress."""
    progress = derived.get("progress") or {}
    done, total, active = progress.get("done", 0), progress.get("total", 0), progress.get("active", 0)
    return {"done": done, "total": total, "active": active,
            "completion": (done / total * 100) if total else 0}


def parity_report(root: str | Path | None = None, *, corr: str | None = None) -> dict[str, Any]:
    """Exact legacy-vs-derived diff over the parity keys (U36 G2 proof).

    `ok` is True iff the fossil view and the derived view agree on every key.
    The fossil file is a single projection, so it is only comparable
    for the correlation it was written under: with no `corr` the fossil's own
    non-empty correlation scopes the derivation, an explicit `corr=''`
    is no-scope (fail-closed incomparable, like None), and any supplied
    `corr` different from the fossil's makes the report incomparable
    (`comparable` False, empty diff).
    """
    legacy_full = SwarmStateStore(root=root)._read_fossil()
    fossil_corr = legacy_full.get("correlation_id")
    effective_corr = corr if corr is not None else fossil_corr
    derived_full = derive_swarm_state(root, corr=effective_corr)
    legacy = {k: legacy_full.get(k) for k in _PARITY_KEYS}
    derived = {k: derived_full.get(k) for k in _PARITY_KEYS}
    if effective_corr is None or effective_corr == "":
        # No-scope (no corr supplied and the fossil carries none): there is
        # no explicit correlation to certify parity for, so fail closed as
        # incomparable rather than comparing against a global aggregate.
        return {
            "ok": False,
            "comparable": False,
            "reason": "no correlation supplied and fossil carries no correlation_id; parity requires an explicit corr",
            "diff": {},
            "legacy": legacy,
            "derived": derived,
        }
    if fossil_corr != effective_corr:
        return {
            "ok": False,
            "comparable": False,
            "reason": "fossil correlation_id does not match corr; fossil is a single global projection",
            "diff": {},
            "legacy": legacy,
            "derived": derived,
        }
    diff = {k: {"legacy": legacy[k], "derived": derived[k]} for k in _PARITY_KEYS if legacy[k] != derived[k]}
    return {"ok": not diff, "comparable": True, "diff": diff, "legacy": legacy, "derived": derived}


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


class TriggerStore:
    """Dedup store for hook trigger firings (n3/n7). Atomic check-set per G-atomic-check-set."""

    def __init__(self, path: str | Path | None = None, *, root: str | Path | None = None):
        self.path = Path(path) if path else _db_path(root)
        self._init_schema()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS trigger_firings (
                    id TEXT PRIMARY KEY,
                    ts REAL NOT NULL,
                    correlation_id TEXT,
                    brief_hash TEXT,
                    fired INTEGER DEFAULT 1
                )
            """)
            conn.commit()
        finally:
            conn.close()

    def seen_trigger(self, trigger_id: str, *, correlation_id: str | None = None, brief_hash: str | None = None) -> bool:
        """Atomic check + set. Returns True if already seen (no fire).

        ``correlation_id=None`` stores SQL NULL and ``''`` stores '';
        the column is nullable and the insert binds the value as given,
        so the None/'' distinction is preserved, never coerced.
        ``trigger_id=None`` raises TypeError and ``''`` raises ValueError:
        None binds SQL NULL, which ``WHERE id=NULL`` never matches (every
        call would insert a fresh row and refire), and '' would coalesce
        distinct empty-id triggers into one row. Both are rejected like
        an absent trigger_id instead of being recorded.
        """
        if trigger_id is None:
            raise TypeError("trigger_id must be a non-empty string, not None")
        if trigger_id == "":
            raise ValueError("trigger_id must be a non-empty string")
        conn = sqlite3.connect(self.path)
        try:
            with _tx(conn):
                cur = conn.execute("SELECT 1 FROM trigger_firings WHERE id = ?", (trigger_id,))
                if cur.fetchone():
                    return True
                conn.execute(
                    "INSERT INTO trigger_firings (id, ts, correlation_id, brief_hash) VALUES (?, ?, ?, ?)",
                    (trigger_id, time.time(), correlation_id, brief_hash),
                )
            return False
        finally:
            conn.close()

    def record(self, trigger_id: Any = _ABSENT, *, correlation_id: Any = _ABSENT, brief_hash: Any = _ABSENT, **kw: Any) -> bool:
        """Deprecated alias for seen_trigger (kept for external/script/hook callers).

        Accepts the historical keyword spellings (``corr=``, ``id=``) via
        ``**kw``. This deprecated alias preserves its historical
        trigger_id semantics (F-74), unlike strict seen_trigger:
        ``None`` stores SQL NULL and always fires (``WHERE id=NULL``
        never matches), ``''`` dedupes on the empty id; other ids
        delegate the atomic check-set to seen_trigger. A duplicate
        value via an alias raises TypeError.
        Absent ``brief_hash`` resolves to None, exactly like seen_trigger.
        """
        # Validate before warn(): under warnings-as-errors the
        # DeprecationWarning would otherwise mask the intended TypeError,
        # and unknown kwargs must be rejected here, not delegated.
        # Sentinels distinguish "absent" from an explicit ''/None, so an
        # explicit None plus its alias is a duplicate, while '' delegates.
        _missing = object()
        id_kw = kw.pop("id", _missing)
        tid_kw = kw.pop("trigger_id", _missing)
        corr_kw = kw.pop("corr", _missing)
        if trigger_id is not _ABSENT and (id_kw is not _missing or tid_kw is not _missing):
            raise TypeError("record() got multiple values for argument 'trigger_id'")
        if id_kw is not _missing and tid_kw is not _missing:
            raise TypeError("record() got multiple values for argument 'trigger_id'")
        if trigger_id is _ABSENT:
            if id_kw is not _missing:
                trigger_id = id_kw
            elif tid_kw is not _missing:
                trigger_id = tid_kw
        if trigger_id is _ABSENT:
            raise TypeError("record() missing required argument: 'trigger_id'")
        if kw:
            raise TypeError(f"record() got an unexpected keyword argument '{next(iter(kw))}'")
        if correlation_id is not _ABSENT and corr_kw is not _missing:
            raise TypeError("record() got multiple values for argument 'correlation_id'")
        if correlation_id is _ABSENT:
            correlation_id = corr_kw if corr_kw is not _missing else None
        # Like SwarmStateStore.update(): a warnings-as-errors filter must
        # not abort the (still-supported) delegation/dedup record.
        try:
            warnings.warn(
                "TriggerStore.record is deprecated; use seen_trigger instead",
                DeprecationWarning, stacklevel=2,
            )
        except DeprecationWarning:
            pass
        brief = None if brief_hash is _ABSENT else brief_hash
        if trigger_id is None or trigger_id == "":
            # Historical deprecated-caller semantics (F-74): None binds
            # SQL NULL (never matches, always fires), '' dedupes; the
            # strict seen_trigger rejection would break those callers.
            conn = sqlite3.connect(self.path)
            try:
                with _tx(conn):
                    if trigger_id is not None:
                        cur = conn.execute("SELECT 1 FROM trigger_firings WHERE id = ?", (trigger_id,))
                        if cur.fetchone():
                            return True
                    conn.execute(
                        "INSERT INTO trigger_firings (id, ts, correlation_id, brief_hash) VALUES (?, ?, ?, ?)",
                        (trigger_id, time.time(), correlation_id, brief),
                    )
                return False
            finally:
                conn.close()
        return self.seen_trigger(trigger_id, correlation_id=correlation_id, brief_hash=brief)

    def forget(self, trigger_id: str) -> None:
        """Delete one firing row so an identical retry can claim it again. Used when the spawn that claimed it failed."""
        conn = sqlite3.connect(self.path)
        try:
            with _tx(conn):
                conn.execute("DELETE FROM trigger_firings WHERE id = ?", (trigger_id,))
        finally:
            conn.close()


class SwarmStateStore:
    """Light obs projection store for full states (LOADING IN_PROGRESS COMPLETED FAILED EMPTY ERROR + compat) (n5/n6) + stale guard (n7). Primary .claude for advertised, .swarm mirror.
    Wired for gsd-autonomous workflowz ultrathink orchestrate , OMP session visibility, subagent IDs, states listed.
    Added support emit for error agg (via extra), perID partial on FAILED/ERROR. Isolate errors w/ try.
    """
    STATES = ("PENDING", "LOADING", "IN_PROGRESS", "INITIALIZING", "FIRED", "RUNNING", "PARTIAL_FAILURE", "COMPLETED", "COMPLETE", "FAILED", "EMPTY", "ERROR")
    def __init__(self, path: str | Path | None = None, *, root: str | Path | None = None):
        try:
            self.root = Path(root) if root else Path(".")
            self.claude_path = claude_state_dir(self.root / ".claude") / "swarm-state.json"
            self.swarm_path = swarm_dir(root, create=True) / "swarm-state.json"
            if not self.claude_path.exists():  # an existing file means an existing directory: the mkdir syscall is only for a first write
                self.claude_path.parent.mkdir(parents=True, exist_ok=True)
                self._write(self.claude_path, {"version": "1.0", "swarm_state": "INITIALIZING", "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "progress": {}})
            if not self.swarm_path.exists():
                self._write(self.swarm_path, {"version": "1.0", "swarm_state": "INITIALIZING", "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "progress": {}})
        except Exception:
            # isolate init
            self.root = Path(".")
            self.claude_path = claude_state_dir(self.root / ".claude") / "swarm-state.json"
            self.swarm_path = self.root / "swarm-state.json"

    def _write(self, p: Path, data: dict[str, Any], text: str | None = None) -> None:
        """Atomically write `data` as JSON (or `text`, its rendering when the caller already has it); failures are isolated."""
        try:
            write_text_atomic(p, json.dumps(data, indent=2) + "\n" if text is None else text)
        except Exception:
            pass  # isolate

    def update(self, state: str, *, corr: str | None = None, progress: dict[str, Any] | None = None, extra: dict[str, Any] | None = None, gsd_state: str | None = None) -> dict[str, Any]:
        """Extend update to support gsd states (LOADING IN_PROGRESS etc), immediate state transitions for OMP gsd.
        Support error_agg, perID partial when state FAILED/ERROR.
        """
        try:
            if state_source() == "derived":
                # A warnings-as-errors filter must not abort the still-supported
                # fossil write; the deprecation is signalled/counted either way.
                try:
                    _note_fossil_write_deprecation()
                except DeprecationWarning:
                    pass
            if gsd_state:
                state = gsd_state
            if state not in self.STATES:
                gsd_state_map = {
                    "IN_PROGRESS": "RUNNING",
                    "COMPLETED": "COMPLETE",
                    "EMPTY": "PENDING",
                    "ERROR": "FAILED",
                    "STREAMING": "RUNNING",
                }
                state = gsd_state_map.get(state, state if state in self.STATES else "INITIALIZING")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            data = {
                **(extra or {}),
                "version": "1.0",
                "correlation_id": corr,
                "swarm_state": state,
                "updated_at": now,
                "progress": progress or {},
            }
            if state in ("FAILED", "ERROR") and extra and extra.get("per_id_partial"):
                _partial = extra.get("per_id_partial") if isinstance(extra.get("per_id_partial"), dict) else {}
                data["error_partial"] = {"subagent_id": extra.get("subagent_id") or _partial.get("subagent_id"),
                                         "agg": extra.get("error_agg") or _partial.get("agg")}
            if extra and extra.get("error_agg"):
                data["error_agg"] = extra.get("error_agg")
            try:
                text: str | None = json.dumps(data, indent=2) + "\n"  # rendered once for both files
            except Exception:
                text = None  # unserialisable: each _write isolates it itself, nothing is written
            self._write(self.claude_path, data, text)
            self._write(self.swarm_path, data, text)
            sub_id = (extra or {}).get("subagent_id")
            slc = (extra or {}).get("slice_id") or (extra or {}).get("task_slice")
            try:
                self.append_gsd_audit("state_update", subagent_id=sub_id, task_slice=slc, state=state, identity=corr)
            except Exception:
                pass
            return data
        except Exception:
            return {"swarm_state": state, "error": "update_isolated"}

    def _read_fossil(self) -> dict[str, Any]:
        try:
            if self.claude_path.exists():
                loaded: dict[str, Any] = json.loads(self.claude_path.read_text())
                return loaded
            return {}
        except Exception:
            return {}

    def get(self, *, corr: str | None = None) -> dict[str, Any]:
        """Public read API. Legacy mode returns the fossil file as before
        only for the scope it was written under (an exactly matching
        corr, including the historical corr=None fossil for a no-arg
        read): a no-arg read against a fossil written under a named
        correlation gets the fail-closed no-scope derived view, and a
        named corr the fossil was not written for gets that corr's
        derived view, never another correlation's fossil state.
        Derived mode overlays the TaskStore-derived view
        (swarm_state/progress win; fossil extras, version and updated_at are
        preserved on a matched read). On a mismatched-corr read the
        derived state/progress/correlation win and the bare derived view
        is returned: no fossil extras of any kind (state, provenance,
        identity, or generic keys such as note/custom payloads) leak
        across the correlation boundary.
        With no corr the derivation is scoped to the fossil's own
        correlation_id (None = historical global, '' = empty-string scope).
        When the Task Store is unreadable (derived ERROR with no rows) or
        empty, the derived ERROR/EMPTY wins (never masked by a stale fossil
        state); the fossil divergence is named in
        ``state_divergence``/``derived_state``."""
        fossil = self._read_fossil()
        fossil_corr = fossil.get("correlation_id")
        if state_source() != "derived":
            # Historical contract (F-68/F-73), narrowed (F-79): legacy
            # mode is the rollback path and returns the fossil verbatim
            # only for an exactly matched corr -- for a no-arg read
            # (corr=None) that means a corr=None fossil (the historical
            # global, e.g. a RUNNING fossil via update(corr=None)),
            # which must not collapse to derived EMPTY. A no-arg read
            # against a fossil written under a named correlation (e.g.
            # build_swarm_state(corr=A) persisting A's COMPLETED) must
            # not receive A's state/progress/extras: it gets the
            # fail-closed no-scope derived view. A mismatched named
            # corr likewise derives its own view.
            if fossil_corr == corr:
                return fossil
            return derive_swarm_state(self.root, corr=corr)
        # Derived mode (F-75/F-80): no fossil extras of any kind leak
        # across scopes -- mismatched and no-scope reads return the
        # bare derived view (generic extras such as note/custom
        # payloads written under the fossil's correlation do not
        # survive onto another correlation's or a no-scope view).
        # Only a matched read (below) preserves fossil extras.
        if corr == "":
            return derive_swarm_state(self.root, corr="")
        if corr is not None and fossil_corr != corr:
            return derive_swarm_state(self.root, corr=corr)
        effective_corr = corr if corr is not None else fossil_corr
        if effective_corr is None or effective_corr == "":
            # No-scope (no corr and no real fossil corr): bare derived
            # EMPTY; no fossil state/extras leak.
            return derive_swarm_state(self.root, corr=None)
        derived = derive_swarm_state(self.root, corr=effective_corr)
        # Matched (explicit, or implicit resolving to the fossil's corr):
        # same scope, so all non-state fossil extras -- generic and
        # identity -- are preserved; metrics are recomputed below.
        merged = {k: v for k, v in fossil.items() if k not in _FOSSIL_STATE_KEYS}
        merged.update(derived)
        merged["consolidated_metrics"] = _consolidated_metrics(derived)
        if fossil.get("version") is not None:
            merged["version"] = fossil["version"]
        if fossil.get("updated_at"):
            merged["updated_at"] = fossil["updated_at"]
        fossil_state = fossil.get("swarm_state")
        derived_progress = derived.get("progress") or {}
        unavailable_or_empty = derived.get("swarm_state") in ("ERROR", "EMPTY") and not derived_progress.get("total")
        if unavailable_or_empty and fossil_state and fossil_state != derived.get("swarm_state"):
            merged["derived_state"] = derived.get("swarm_state")
            merged["derived_progress"] = derived.get("progress")
            merged["state_divergence"] = {
                "derived_state": derived.get("swarm_state"),
                "fossil_state": fossil_state,
                "reason": "derived view is EMPTY/ERROR (empty or unreadable Task Store); derived state preserved",
            }
        return merged

    def append_gsd_line(self, line: str, *, root: str | Path | None = None, state: str | None = None) -> None:
        try:
            state_md = gsd_state_path()
            if state_md is not None and state_md.exists():
                with state_md.open("a") as f:
                    suffix = f" state={state}" if state else ""
                    f.write(f"swarm: {line}{suffix}\n")
        except Exception:
            pass  # isolate

    def append_gsd_audit(self, event: str, *, subagent_id: str | None = None, task_slice: str | None = None, state: str | None = None, identity: str | None = None, root: str | Path | None = None) -> None:
        """Add separate audit log fn for lifecycle and identities... Support error agg contexts."""
        try:
            base = Path(root) if root else self.root
            log_path = swarm_dir(base, create=True) / "gsd-lifecycle-audit.log"
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            sub = (subagent_id or "").replace("\n", " ")[:100]
            slc = (task_slice or "").replace("\n", " ")[:100]
            st = (state or "").replace("\n", " ")[:32]
            idt = (identity or "").replace("\n", " ")[:100]
            entry = f"{ts} event={event} subagent_id={sub} task_slice={slc} state={st} identity={idt}\n"
            append_text(log_path, entry)
        except Exception:
            pass  # isolate


# compat thin
def get_trigger_store(root: str | Path | None = None) -> TriggerStore:
    return TriggerStore(root=root)


def get_swarm_state_store(root: str | Path | None = None) -> SwarmStateStore:
    return SwarmStateStore(root=root)
