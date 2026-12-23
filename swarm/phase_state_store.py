"""Phase STATE persistence (W2.2) — atomic STATE via existing state_store.

Design: docs/design-orchestration-SPE-38340.md §§6, 10.3.
Layer: data (implements scheduler_ports.PhaseStatePort / StateFilePort).

Reuse of ``swarm/state_store.py`` (read, no duplicate):
- DB path: ``state_store._db_path`` (``<swarm_dir>/tasks.db``) — same file,
  new tables (``phase_state`` per §10.3). Never a second database.
- Transaction discipline: ``state_store._tx`` (``BEGIN IMMEDIATE``) —
  single-writer lease; loser raises instead of interleaving.
- Atomic publish: ``swarm.atomic_file.write_text_atomic`` — temp sibling +
  ``os.replace`` exactly as §6.1 requires (same helper state_store uses).
- Errors: ``swarm.errors.SwarmError`` (E-CONTRACT for illegal transitions,
  E-INPUT for malformed state).

``TriggerStore`` / ``SwarmStateStore`` in state_store cover hook firings
and the swarm-run projection (swarm-state.json) — different concerns; this
module does not reimplement them.

GAPS recorded (new code needed beyond existing state_store):
- G-STATE-1: No ``phase_state`` table / per-phase verdict store existed.
  Added here (§10.3 schema, verbatim columns).
- G-STATE-2: No STATE.md frontmatter parser/serializer existed
  (``gsd_state_path`` only resolves a path). Added minimal frontmatter
  parse/serialize here; body is preserved verbatim.
- G-STATE-3: No lifecycle guard enforcement existed. Added §4.3 guards
  (digest/debt/awaiting requirements) in ``transition_phase``.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from .atomic_file import write_text_atomic
from .errors import ErrorCode, SwarmError
from .scheduler_ports import LEGAL_TRANSITIONS, PhaseVerdict
from .state_store import _db_path, _tx

__all__ = ["PhaseStateStore", "STATE_GAPS", "VERDICT_TO_PHASE_STATE",
           "parse_frontmatter", "phase_state_for_verdict", "serialize_state_md"]

STATE_GAPS: tuple[str, ...] = (
    "G-STATE-1 phase_state table is new (§10.3); state_store had only trigger_firings",
    "G-STATE-2 STATE.md frontmatter parse/serialize is new; state_store had only gsd_state_path resolver",
    "G-STATE-3 lifecycle guard enforcement is new; state_store had no transition table",
)

#: U30 mapping table (data): Core verdict (scheduler_ports.PhaseVerdict — the
#: exact source verdict type; workbook STEP_STATES are a separate U29 axis,
#: not translated here) -> phase-state target `stage` value. Total over the
#: enum; the applied row's `verdict` slot is always the verdict value.
#: unverified/not_run park back at their pre-verdict stages; all other
#: verdicts are verdict-as-state, matching transition_phase's convention.
VERDICT_TO_PHASE_STATE: dict[PhaseVerdict, str] = {
    PhaseVerdict.UNVERIFIED: "verification",
    PhaseVerdict.PASSED: "passed",
    PhaseVerdict.PASSED_WITH_DEBT: "passed_with_recorded_debt",
    PhaseVerdict.GAPS_FOUND: "gaps_found",
    PhaseVerdict.HUMAN_NEEDED: "human_needed",
    PhaseVerdict.FAILED: "failed",
    PhaseVerdict.NOT_RUN: "undiscussed",
}


#: ``passed_with_debt`` is the enum member's name spelled as a value; accept
#: it as an alias for the canonical ``passed_with_recorded_debt`` value so
#: stage- and verdict-shaped inputs for that verdict cannot diverge.
_VERDICT_ALIASES: dict[str, PhaseVerdict] = {
    "passed_with_debt": PhaseVerdict.PASSED_WITH_DEBT}

#: Verdicts that park a row at their mapped stage (all but the pre-verdict
#: unverified/not_run), as canonical values plus the alias above.
_REST_VERDICTS: frozenset[str] = frozenset({
    *(v.value for v in PhaseVerdict
      if v not in (PhaseVerdict.UNVERIFIED, PhaseVerdict.NOT_RUN)),
    *_VERDICT_ALIASES})

#: Stage -> verdict for every verdict-as-state target, keyed by both the
#: mapped stage and the verdict value (plus the alias). Routing a stage
#: through this table never depends on stage == verdict coinciding.
_STAGE_TO_VERDICT: dict[str, PhaseVerdict] = {}
for _v, _s in VERDICT_TO_PHASE_STATE.items():
    if _v not in (PhaseVerdict.UNVERIFIED, PhaseVerdict.NOT_RUN):
        _STAGE_TO_VERDICT[_s] = _v
        _STAGE_TO_VERDICT[_v.value] = _v
_STAGE_TO_VERDICT.update(_VERDICT_ALIASES)
del _v, _s


def _resolve_verdict(verdict: PhaseVerdict | str) -> PhaseVerdict | None:
    if isinstance(verdict, PhaseVerdict):
        return verdict
    if not isinstance(verdict, str):
        return None
    if verdict in _VERDICT_ALIASES:
        return _VERDICT_ALIASES[verdict]
    try:
        return PhaseVerdict(verdict)
    except ValueError:
        return None


def _canonical_stage(stage: str) -> str:
    """Mapped stage for a verdict-as-state/alias stage spelling (F16);
    ordinary stage labels pass through unchanged. The pre-verdict
    verdict spellings 'unverified'/'not_run' likewise canonicalise to
    their mapped stages (F17/F53), so no writer can seat a row at
    stage='unverified'/'not_run' — neither its mapped stage nor a
    legal stage, from which apply_verdict could never proceed."""
    v = _STAGE_TO_VERDICT.get(stage)
    if v is not None:
        return VERDICT_TO_PHASE_STATE[v]
    rv = _resolve_verdict(stage)
    if rv in (PhaseVerdict.UNVERIFIED, PhaseVerdict.NOT_RUN):
        return VERDICT_TO_PHASE_STATE[rv]
    return stage


def phase_state_for_verdict(verdict: PhaseVerdict | str) -> str:
    """Target phase `stage` for a Core verdict. Unknown verdict is loud
    (E-INPUT) — the table is total, so a miss means a bogus input."""
    v = _resolve_verdict(verdict)
    if v is None:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown verdict {verdict!r}",
                         field="verdict")
    return VERDICT_TO_PHASE_STATE[v]


_PHASE_RE = re.compile(r"^[0-9]+(\.[0-9]+)*$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)

#: Private capability for owner writes (apply_verdict / transition_phase
#: internals). Identity-checked: a plain ``True`` (or anything else a
#: caller picks) does not satisfy the fence.
_VERDICT_OWNER = object()

#: The only caller-supplied payload keys apply_verdict/transition_phase
#: accept via ``**fields``. Everything else — stage, verdict, evidence,
#: phase_id, correlation_id, updated_at — is owned by the writer methods
#: (evidence only via the typed evidence_digest/ruling_ref parameters),
#: so fields cannot smuggle guard inputs past the typed parameters.
_PAYLOAD_FIELDS = frozenset({"holds", "awaiting", "debt"})

#: Verdict-as-state stages a raw put may never use to create a fresh row
#: (F4): parking there manufactures a terminal verdict row with only
#: format-level guard checks; the legal predecessor edge must be taken
#: through apply_verdict/transition_phase instead.
_FRESH_PUT_REST_STAGES = frozenset(_STAGE_TO_VERDICT) | {"verification", "executing"}
_FRESH_PUT_REST_VERDICTS = _REST_VERDICTS

#: Stages that park a row mid-hold (intermediate, not verdict-as-state):
#: a fresh row there may carry a REST verdict as its last-known verdict
#: (hold seeding), because the mapped verdict stage is not claimed.
_HOLD_STAGES = frozenset({"blocked_hold", "conflict_hold"})

#: Known phase stages: every stage named by the §4.3 legal-transition
#: table, plus the hold stages this module treats as parked stages. A
#: fresh raw put outside this set would seat a row no legal edge can
#: leave (F3).
_KNOWN_PHASE_STAGES = frozenset(
    {s for _edge in LEGAL_TRANSITIONS for s in _edge} | _HOLD_STAGES)


def _holds_preserved(existing_holds: list[Any], new_holds: list[Any]) -> bool:
    """True iff every stored hold survives in ``new_holds`` with at
    least its stored multiplicity (F35): additions/reordering pass,
    dropping or de-duplicating a stored hold fails — unlike plain
    ``in`` membership, which a duplicate stored hold would bypass."""
    if not existing_holds:
        return True
    remaining = Counter(json.dumps(h, sort_keys=True) for h in new_holds)
    for h in existing_holds:
        key = json.dumps(h, sort_keys=True)
        if remaining.get(key, 0) <= 0:
            return False
        remaining[key] -= 1
    return True


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _check_phase_id(phase_id: str) -> str:
    if not isinstance(phase_id, str) or not _PHASE_RE.match(phase_id):
        raise SwarmError(ErrorCode.E_INPUT, f"invalid phase_id {phase_id!r}", field="phase_id")
    return phase_id


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split STATE.md into (frontmatter dict, body). Fails closed with
    E-INPUT on missing/malformed frontmatter — never guesses."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        raise SwarmError(ErrorCode.E_INPUT, "STATE.md missing frontmatter block", field="state_md")
    front: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, _, raw = line.partition(":")
        front[key.strip()] = raw.strip().strip('"').strip("'")
    return front, text[m.end():]


def serialize_state_md(frontmatter: dict[str, Any], body: str) -> str:
    lines = ["---"]
    for key, value in frontmatter.items():
        lines.append(f"{key}: {value}")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


class PhaseStateStore:
    """SQLite projection (§10.3 ``phase_state``) + atomic STATE.md file.

    Single-writer via ``BEGIN IMMEDIATE`` (state_store._tx). Every write is
    read-then-guarded-then-published; the file is never appended in place.
    """

    def __init__(self, path: str | Path | None = None, *, root: str | Path | None = None):
        self.path = Path(path) if path else _db_path(root)
        self._init_schema()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS phase_state (
                  phase_id TEXT PRIMARY KEY, stage TEXT NOT NULL, verdict TEXT NOT NULL,
                  holds_json TEXT NOT NULL DEFAULT '[]', awaiting_json TEXT,
                  debt_json TEXT NOT NULL DEFAULT '[]', evidence_json TEXT NOT NULL DEFAULT '{}',
                  updated_at TEXT NOT NULL, correlation_id TEXT NOT NULL,
                  pending_emit_json TEXT
                )
            """)
            # Outbox for the loop-contract event (F6): migration for rows
            # created before the column existed.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(phase_state)")}
            if "pending_emit_json" not in cols:
                conn.execute("ALTER TABLE phase_state ADD COLUMN pending_emit_json TEXT")
            conn.commit()
        finally:
            conn.close()

    def _conn(self) -> sqlite3.Connection:
        # Generous busy timeout: _flush_pending holds BEGIN IMMEDIATE
        # across the emit (the outbox claim, F2), so a concurrent
        # flusher waits here instead of failing on a locked database.
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "phase_id": row["phase_id"],
            "stage": row["stage"],
            "verdict": row["verdict"],
            "holds": json.loads(row["holds_json"]),
            "awaiting": json.loads(row["awaiting_json"]) if row["awaiting_json"] else None,
            "debt": json.loads(row["debt_json"]),
            "evidence": json.loads(row["evidence_json"]),
            "updated_at": row["updated_at"],
            "correlation_id": row["correlation_id"],
        }

    @staticmethod
    def _default_state(phase_id: str) -> dict[str, Any]:
        return {"phase_id": phase_id, "stage": "undiscussed", "verdict": "not_run",
                "holds": [], "awaiting": None, "debt": [], "evidence": {},
                "updated_at": None, "correlation_id": None}

    def _read_conn(self, conn: sqlite3.Connection, phase_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """Read (state, pending-emit payload) on an open connection. Callers
        hold ``_tx`` (BEGIN IMMEDIATE) so check-and-write is atomic."""
        row = conn.execute("SELECT * FROM phase_state WHERE phase_id=?", (phase_id,)).fetchone()
        if row is None:
            return None, None
        pending = row["pending_emit_json"] if "pending_emit_json" in row.keys() else None
        return self._row_to_dict(row), pending

    @staticmethod
    def _insert_conn(conn: sqlite3.Connection, state: dict[str, Any], pending_json: str | None) -> None:
        # F16: canonicalise on write so an alias spelling (passed_with_debt)
        # can never seat a non-canonical stage/verdict row that later
        # redelivery/legal-edge checks fail to recognise.
        _stage = _canonical_stage(state.get("stage", "undiscussed"))
        _resolved_v = _resolve_verdict(state.get("verdict", "not_run"))
        _verdict = _resolved_v.value if _resolved_v is not None else state.get("verdict", "not_run")
        conn.execute(
            "INSERT OR REPLACE INTO phase_state (phase_id, stage, verdict, holds_json,"
            " awaiting_json, debt_json, evidence_json, updated_at, correlation_id,"
            " pending_emit_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (state["phase_id"], _stage, _verdict,
             json.dumps(state.get("holds", [])),
             json.dumps(state["awaiting"]) if state.get("awaiting") else None,
             json.dumps(state.get("debt", [])),
             json.dumps(state.get("evidence", {})),
             state.get("updated_at") or _now(), state.get("correlation_id") or "",
             pending_json),
        )

    def _has_row(self, phase_id: str) -> bool:
        conn = self._conn()
        try:
            return conn.execute("SELECT 1 FROM phase_state WHERE phase_id=?",
                                (phase_id,)).fetchone() is not None
        finally:
            conn.close()

    def get_phase_state(self, phase_id: str) -> dict[str, Any]:
        _check_phase_id(phase_id)
        conn = self._conn()
        try:
            state, _pending = self._read_conn(conn, phase_id)
            return state if state is not None else self._default_state(phase_id)
        finally:
            conn.close()

    @staticmethod
    def _check_fields(fields: dict[str, Any]) -> None:
        bad = sorted(set(fields) - _PAYLOAD_FIELDS)
        if bad:
            raise SwarmError(ErrorCode.E_INPUT,
                             f"unsupported phase_state field(s) {bad}; allowed payload "
                             f"fields are {sorted(_PAYLOAD_FIELDS)} (evidence goes "
                             "through evidence_digest/ruling_ref)",
                             field=bad[0])
        if "holds" in fields and not isinstance(fields["holds"], list):
            raise SwarmError(ErrorCode.E_INPUT, "holds must be a list", field="holds")
        if "holds" in fields:
            PhaseStateStore._check_hold_entries(fields["holds"])
        if "debt" in fields and not isinstance(fields["debt"], list):
            raise SwarmError(ErrorCode.E_INPUT, "debt must be a list", field="debt")
        if "awaiting" in fields and fields["awaiting"] is not None \
                and not isinstance(fields["awaiting"], dict):
            raise SwarmError(ErrorCode.E_INPUT, "awaiting must be an object or null", field="awaiting")

    @staticmethod
    def _check_hold_entries(holds: Any) -> None:
        # F-66: malformed entries must fail loudly, never be silently
        # filtered out of the held-phase guard.
        if holds is None:
            return
        if not isinstance(holds, list):
            raise SwarmError(ErrorCode.E_INPUT, "holds must be a list", field="holds")
        for h in holds:
            if not isinstance(h, dict) or not isinstance(h.get("kind"), str) or not h.get("kind"):
                raise SwarmError(ErrorCode.E_INPUT,
                                 "holds entries must be objects with a non-empty string kind",
                                 field="holds")

    @staticmethod
    def _check_put_fence(existing: dict[str, Any], stage: str, verdict: str,
                         state: dict[str, Any] | None = None) -> None:
        """Single-writer fence for raw puts on an existing row (in-tx)."""
        # Canonical comparison: alias spellings of the same verdict
        # (passed_with_debt == passed_with_recorded_debt) are not a
        # verdict change — _check_guards/_resolve_verdict treat them alike.
        _new_v = _resolve_verdict(verdict)
        _old_v = _resolve_verdict(existing["verdict"])
        # F38/F63: a resolvable-vs-resolvable mismatch is a verdict
        # change; a legacy garbage stored verdict must not make every
        # same-stage put fail when the new verdict is pre-verdict (the
        # new verdict is validated by _check_guards below in any case),
        # but a resolvable REST verdict over an unresolvable stored
        # verdict differs by construction and must go through
        # apply_verdict like any other verdict change.
        if _new_v is not None and (
                (_old_v is not None and _new_v != _old_v) or
                (_old_v is None and _new_v.value in _REST_VERDICTS)):
            raise SwarmError(
                ErrorCode.E_POLICY,
                "phase verdict changes must go through "
                "PhaseStateStore.apply_verdict (single verdict writer)",
                field="verdict")
        # Canonicalize stage spellings (alias and pre-verdict verdict
        # spellings alike) via _canonical_stage, as _insert_conn/
        # apply_verdict/transition_phase do, so same-stage comparisons
        # recognise unverified==verification / not_run==undiscussed on
        # either side (F2).
        stage = _canonical_stage(stage)
        _existing_stage = _canonical_stage(existing["stage"])
        _existing_verdict = _resolve_verdict(existing["verdict"])
        mapped = VERDICT_TO_PHASE_STATE[_existing_verdict] if _existing_verdict else None
        if stage == _existing_stage:
            if state is not None:
                _new_ev = state.get("evidence") or {}
                _stored_ev = existing.get("evidence") or {}
                # F7: never plant/change a verifier_digest via raw put —
                # on a pre-verdict row it would be inherited verbatim by a
                # later apply_verdict(PASSED, evidence_digest=None).
                _planted = _new_ev.get("verifier_digest")
                if _planted and _planted != _stored_ev.get("verifier_digest"):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot plant evidence.verifier_digest; "
                        "verifier evidence is owned by apply_verdict",
                        field="evidence")
                # F23: ruling provenance likewise cannot be planted by a
                # same-stage raw put on a pre-verdict row, where it would
                # be inherited into a later verdict row.
                _planted_ruling = _new_ev.get("ruling_ref")
                if _planted_ruling != _stored_ev.get("ruling_ref") \
                        and (_planted_ruling or _stored_ev.get("ruling_ref")):
                    # F29/F30: neither plant/change nor erase a stored
                    # ruling on a pre-verdict row (e.g. verification with
                    # a REST verdict after a legitimate hold exit, where
                    # the verdict-parked block below does not apply) —
                    # a later apply_verdict would inherit the remainder.
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot plant/change/erase evidence.ruling_ref; "
                        "ruling evidence is owned by apply_verdict/"
                        "transition_phase",
                        field="ruling_ref")
                # F11: a same-stage raw put cannot drop a stored hold
                # (additions are fine); otherwise a later put/transition
                # to executing would no longer see the hold at all.
                _new_holds = list(state.get("holds") or [])
                if not _holds_preserved(list(existing.get("holds") or []), _new_holds):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot remove holds at the same stage; "
                        "leaving a hold requires a ruling via "
                        "transition_phase/apply_verdict",
                        field="holds")
                if _existing_stage in _HOLD_STAGES:
                    # F11: a hold-parked row's guard payload is not
                    # free-form either — rewriting it at the same stage
                    # must not quietly unpark the row.
                    if state.get("awaiting") != existing.get("awaiting"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite awaiting of a hold row",
                            field="awaiting")
                    if list(state.get("debt") or []) != list(existing.get("debt") or []):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite debt of a hold row",
                            field="debt")
                    if _new_ev.get("ruling_ref") != _stored_ev.get("ruling_ref"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite evidence.ruling_ref "
                            "of a hold row at the same stage",
                            field="ruling_ref")
                    # F24: provenance (correlation_id) and the rest of the
                    # evidence of a hold-parked row are likewise not
                    # free-form at the same stage.
                    if state.get("correlation_id") != existing.get("correlation_id"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite correlation_id of a "
                            "hold row at the same stage",
                            field="correlation_id")
                    if _new_ev != _stored_ev:
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite evidence of a hold "
                            "row at the same stage",
                            field="evidence")
            # F3: an unchanged stage/verdict raw put must not rewrite the
            # guard evidence that justified a verdict-parked row. The
            # guard-justifying fields (digest, ruling, awaiting, debt)
            # must match the stored row exactly; anything else in
            # evidence (e.g. unit states on a pre-verdict row) is free.
            if mapped is not None and _existing_stage == mapped and state is not None:
                new_ev = state.get("evidence") or {}
                stored_ev = existing.get("evidence") or {}
                for key, field in (("verifier_digest", "evidence"),
                                   ("ruling_ref", "ruling_ref")):
                    if new_ev.get(key) != stored_ev.get(key):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            f"raw put cannot rewrite evidence.{key} of a "
                            "verdict-parked row; verdict evidence is owned "
                            "by apply_verdict",
                            field=field)
                if state.get("awaiting") != existing.get("awaiting"):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot rewrite awaiting of a verdict-parked "
                        "row; verdict payload is owned by apply_verdict",
                        field="awaiting")
                if list(state.get("debt") or []) != list(existing.get("debt") or []):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot rewrite debt of a verdict-parked "
                        "row; verdict payload is owned by apply_verdict",
                        field="debt")
                if existing["verdict"] in _REST_VERDICTS:
                    if state.get("correlation_id") != existing.get("correlation_id"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite correlation_id of a "
                            "verdict-parked row; verdict provenance is "
                            "owned by apply_verdict", field="correlation_id")
                    if list(state.get("holds") or []) != list(existing.get("holds") or []):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite holds of a verdict-parked "
                            "row; verdict payload is owned by apply_verdict",
                            field="holds")
                    if (state.get("evidence") or {}) != stored_ev:
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot rewrite evidence of a "
                            "verdict-parked row; verdict evidence is owned "
                            "by apply_verdict", field="evidence")
            # F48: a same-stage raw put on a pre-verdict row may not
            # plant/change debt, awaiting or holds (additions included)
            # that a later apply_verdict/transition would inherit;
            # verdict payload is owner-supplied only. Evidence keys
            # other than digest/ruling (checked above) stay free for
            # unit-state updates — apply_verdict rebuilds evidence
            # from its own parameters, so they cannot be inherited
            # into a verdict row.
            if state is not None:
                if list(state.get("debt") or []) != list(existing.get("debt") or []):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot plant/change debt; verdict debt is "
                        "owned by apply_verdict", field="debt")
                if state.get("awaiting") != existing.get("awaiting"):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot plant/change awaiting; verdict "
                        "awaiting is owned by apply_verdict", field="awaiting")
                if list(state.get("holds") or []) != list(existing.get("holds") or []):
                    raise SwarmError(
                        ErrorCode.E_POLICY,
                        "raw put cannot plant/change holds; holds are owned "
                        "by transition_phase/apply_verdict", field="holds")
            return
        if mapped is not None and _existing_stage == mapped \
                and _existing_verdict not in (PhaseVerdict.UNVERIFIED, PhaseVerdict.NOT_RUN):
            # F-11: pre-verdict rows (not_run@undiscussed,
            # unverified@verification) are not verdict-parked — stage
            # moves on them take the legal-edge path below.
            raise SwarmError(
                ErrorCode.E_POLICY,
                "stage of a verdict-parked row is bound to its verdict; "
                "stage/verdict changes must go through apply_verdict or "
                "transition_phase",
                field="stage")
        # Only REST (verdict-as-state) stages are barred here; pre-verdict
        # mapped stages (verification/undiscussed) are ordinary targets
        # subject to the legal-edge and hold-exit checks below (F9).
        if stage in _STAGE_TO_VERDICT and stage != mapped:
            raise SwarmError(
                ErrorCode.E_POLICY,
                f"raw put cannot move stage to verdict-as-state {stage!r} "
                "without the matching verdict; use apply_verdict",
                field="stage")
        # F-46: a raw put queues no pending emit, so walking an existing
        # pre-verdict row along LEGAL_TRANSITIONS into verification/
        # executing would seat the apply_verdict predecessor unaudited;
        # those stages are reachable only via the audited owner writers.
        if stage in ("verification", "executing"):
            raise SwarmError(
                ErrorCode.E_POLICY,
                f"raw put cannot move stage {existing['stage']} -> {stage} "
                "unaudited; use transition_phase/apply_verdict",
                field="stage")
        if (_existing_stage, stage) not in LEGAL_TRANSITIONS:
            raise SwarmError(
                ErrorCode.E_POLICY,
                f"raw put cannot move stage {existing['stage']} -> {stage} "
                "(illegal transition); use transition_phase",
                field="stage")
        # F7 (stage-change): a raw put may not introduce/change a digest.
        _new_ev2 = (state or {}).get("evidence") or {}
        _planted2 = _new_ev2.get("verifier_digest")
        if _planted2 and _planted2 != (existing.get("evidence") or {}).get("verifier_digest"):
            raise SwarmError(
                ErrorCode.E_POLICY,
                "raw put cannot plant evidence.verifier_digest; "
                "verifier evidence is owned by apply_verdict",
                field="evidence")
        # F23 (stage-change): a ruling_ref may only be introduced by a
        # raw put when leaving a hold stage (required there, below);
        # planting one on any other stage change would let invented
        # ruling provenance be inherited into a later verdict row.
        _planted_ruling2 = _new_ev2.get("ruling_ref")
        _stored_ruling2 = (existing.get("evidence") or {}).get("ruling_ref")
        if _planted_ruling2 != _stored_ruling2 \
                and (_planted_ruling2 or _stored_ruling2):
            # F29/F30: no hold-exit exemption — a raw put may neither
            # invent a ruling to leave a hold nor erase a stored one on
            # a stage change; ruling provenance is owner-written only.
            raise SwarmError(
                ErrorCode.E_POLICY,
                "raw put cannot plant/change/erase evidence.ruling_ref; "
                "ruling evidence is owned by apply_verdict/transition_phase",
                field="ruling_ref")
        # F1/F11: a legal-table edge out of a hold still needs a ruling, and
        # a held phase is never runnable — the same guards
        # apply_verdict/transition_phase enforce, checked here so a raw
        # put cannot exit a hold (or enter executing while held) by
        # keeping the verdict unchanged.
        if _existing_stage in _HOLD_STAGES:
            # F29: a raw put never exits a hold — it queues no
            # pending_emit for the stage move, so even keeping a stored
            # ruling would launder the exit past the hold-exit guard
            # into a later apply_verdict. Exit only via the owner
            # writers, which emit phase.hold-exit-requires-ruling.
            raise SwarmError(
                ErrorCode.E_POLICY,
                "leaving hold via raw put is not permitted; "
                "use transition_phase/apply_verdict with ruling_ref",
                field="ruling_ref")
        # F11/F35 (stage-change): a raw put never exits a hold (checked
        # above), so it may never drop a stored hold on a stage change
        # either — multiplicity-aware, like the same-stage check.
        _new_holds2 = list((state or {}).get("holds") or [])
        if not _holds_preserved(list(existing.get("holds") or []), _new_holds2):
            raise SwarmError(
                ErrorCode.E_POLICY,
                "raw put cannot remove holds without leaving the hold "
                "stage with a ruling_ref",
                field="holds")
        # F48: a stage-change raw put likewise may not plant/change
        # debt, awaiting or holds on a pre-verdict row.
        if list((state or {}).get("debt") or []) != list(existing.get("debt") or []):
            raise SwarmError(
                ErrorCode.E_POLICY,
                "raw put cannot plant/change debt; verdict debt is "
                "owned by apply_verdict", field="debt")
        if (state or {}).get("awaiting") != existing.get("awaiting"):
            raise SwarmError(
                ErrorCode.E_POLICY,
                "raw put cannot plant/change awaiting; verdict "
                "awaiting is owned by apply_verdict", field="awaiting")
        if _new_holds2 != list(existing.get("holds") or []):
            raise SwarmError(
                ErrorCode.E_POLICY,
                "raw put cannot plant/change holds; holds are owned "
                "by transition_phase/apply_verdict", field="holds")
        if stage == "executing":
            kinds = {h.get("kind") for h in (existing.get("holds") or []) if isinstance(h, dict)}
            kinds |= {h.get("kind") for h in ((state or {}).get("holds") or []) if isinstance(h, dict)}
            if kinds & {"held", "blocked_hold", "conflict_hold"}:
                raise SwarmError(
                    ErrorCode.E_POLICY,
                    "held phase is never runnable; raw put cannot move "
                    "stage to 'executing' while a hold is present",
                    field="holds")

    def put_phase_state(self, state: dict[str, Any], *,
                        _verdict_owner: object = None) -> dict[str, Any]:
        if _verdict_owner is not None and _verdict_owner is not _VERDICT_OWNER:
            raise SwarmError(ErrorCode.E_POLICY,
                             "forged verdict-owner capability refused; verdict "
                             "changes must go through apply_verdict",
                             field="verdict")
        owner = _verdict_owner is _VERDICT_OWNER
        phase_id = _check_phase_id(state.get("phase_id", ""))
        stage = state.get("stage", "undiscussed")
        verdict = state.get("verdict", "not_run")
        corr = state.get("correlation_id") or ""
        if not corr:
            raise SwarmError(ErrorCode.E_INPUT, "correlation_id required", field="correlation_id")
        # Read-fence-guards-write in ONE BEGIN IMMEDIATE transaction, so
        # concurrent writers cannot both pass the checks (no
        # last-writer-wins on separate connections).
        conn = self._conn()
        try:
            with _tx(conn):
                existing, pending = self._read_conn(conn, phase_id)
                if existing is not None and not owner:
                    self._check_put_fence(existing, stage, verdict, state)
                elif existing is None and not owner:
                    # F4: a fresh raw put may seed a pre-verdict/workspace
                    # row, but never manufacture a verdict-parked row —
                    # that takes the legal predecessor edge (from the
                    # undiscussed default) via apply_verdict.
                    _resolved_fresh = _resolve_verdict(verdict)
                    _is_rest_fresh = _resolved_fresh is not None and _resolved_fresh not in (
                        PhaseVerdict.UNVERIFIED, PhaseVerdict.NOT_RUN)
                    # F33: no hold-stage exemption — a fresh raw put
                    # seeding blocked_hold/conflict_hold carrying a REST
                    # verdict launders attacker correlation_id/holds into
                    # a later legitimate hold exit + apply_verdict. Hold
                    # rows are seeded via transition_phase (audited, from
                    # a legal predecessor) or by the owner writer.
                    # F38: compare on the canonicalised stage.
                    _stage_c = _canonical_stage(stage)
                    # F3: an unknown stage would seat a row no legal
                    # edge (apply_verdict/transition_phase) can leave.
                    if _stage_c not in _KNOWN_PHASE_STAGES:
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot create a fresh phase in unknown "
                            f"stage {stage!r}; stage must be a known phase stage",
                            field="stage")
                    if _stage_c in _FRESH_PUT_REST_STAGES or _is_rest_fresh:
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot create a fresh phase in verdict "
                            f"state stage={stage!r} verdict={verdict!r}; "
                            "use apply_verdict from a legal predecessor stage",
                            field="stage" if _stage_c in _FRESH_PUT_REST_STAGES
                            and not _is_rest_fresh else "verdict")
                    if (state.get("evidence") or {}).get("verifier_digest"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot plant evidence.verifier_digest; "
                            "verifier evidence is owned by apply_verdict",
                            field="evidence")
                    if (state.get("evidence") or {}).get("ruling_ref"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot plant evidence.ruling_ref; "
                            "ruling evidence is owned by apply_verdict/"
                            "transition_phase",
                            field="ruling_ref")
                    # F44: forged debt/awaiting on a fresh pre-verdict row
                    # would be inherited into a later verdict; verdict
                    # payload is owner-supplied only (via apply_verdict).
                    if state.get("debt"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot plant debt; verdict debt is "
                            "owned by apply_verdict", field="debt")
                    if state.get("awaiting") is not None:
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot plant awaiting; verdict "
                            "awaiting is owned by apply_verdict",
                            field="awaiting")
                    # F48: holds are likewise not seedable by raw put —
                    # a fresh pre-verdict row must carry no holds a
                    # later verdict/transition could inherit. (Evidence
                    # keys other than digest/ruling, blocked above, are
                    # unit-state updates; apply_verdict rebuilds
                    # evidence from its own parameters.)
                    if state.get("holds"):
                        raise SwarmError(
                            ErrorCode.E_POLICY,
                            "raw put cannot plant holds; holds are owned "
                            "by transition_phase/apply_verdict",
                            field="holds")
                self._check_guards(verdict, state)
                # F1: preserve any unflushed outbox payload — a raw put
                # carries no new transition event of its own, so erasing
                # pending_emit_json would lose the recorded event.
                self._insert_conn(conn, state, pending)
        finally:
            conn.close()
        return self.get_phase_state(phase_id)

    _flush_locks: dict[tuple[str, str], threading.Lock] = {}
    _flush_lock_refs: dict[tuple[str, str], int] = {}
    _flush_locks_guard: threading.Lock = threading.Lock()

    @staticmethod
    def _parse_pending_entries(pending: str | None) -> list[tuple[str | None, dict[str, Any]]]:
        """Decode queued outbox entries as (id, payload) pairs (F36).

        New entries are envelopes ``{"_pending_id", "payload"}`` so a
        flush can remove exactly the entry it emitted — identical
        payloads stay distinguishable across processes, where the
        in-process flush lock does not serialise flushers. Legacy flat
        payloads parse with id ``None`` and are assigned ids (persisted)
        before first emit."""
        if not pending:
            return []
        parsed = json.loads(pending)
        items = list(parsed) if isinstance(parsed, list) else [parsed]
        out: list[tuple[str | None, dict[str, Any]]] = []
        for it in items:
            if isinstance(it, dict) and set(it) == {"_pending_id", "payload"} \
                    and isinstance(it.get("payload"), dict):
                out.append((it.get("_pending_id"), it["payload"]))
            else:
                out.append((None, it))
        return out

    @staticmethod
    def _dump_pending(entries: list[tuple[str | None, dict[str, Any]]]) -> str | None:
        if not entries:
            return None
        return json.dumps([
            {"_pending_id": pid, "payload": p} if pid else p
            for pid, p in entries])

    @staticmethod
    def _parse_pending(pending: str | None) -> list[dict[str, Any]]:
        return [p for _pid, p in PhaseStateStore._parse_pending_entries(pending)]

    @staticmethod
    def _merge_pending(existing: str | None, new_payload: str) -> str:
        """Queue ``new_payload`` behind any still-unflushed event instead
        of overwriting it (F2), under a fresh pending id (F36)."""
        entries = PhaseStateStore._parse_pending_entries(existing)
        entries.append((uuid.uuid4().hex, json.loads(new_payload)))
        dumped = PhaseStateStore._dump_pending(entries)
        return dumped if dumped is not None else new_payload

    def _flush_pending(self, phase_id: str) -> dict[str, Any] | None:
        """Emit the outbox event(s) in order, clearing each only on
        successful emit; a failed emit stays pending for redelivery.

        The emit runs OUTSIDE any BEGIN IMMEDIATE transaction, so a sink
        writing the same DB/path never blocks on our held write lock.
        In-process flushers for this (db, phase) serialize on a lock and
        re-read after the winner clears, so concurrent in-process
        flushers emit once. Exactly-once across processes/the external
        sink is not claimed: a crash between emit and clear redelivers
        (at-least-once); each clear removes one emitted payload from the
        stored queue in its own short transaction, preserving payloads
        queued meanwhile. The per-(db, phase) lock entry is refcounted
        and evicted when the last flusher releases it (F3), so flushed
        phases do not leak lock entries for the life of the process."""
        key = (str(Path(self.path).resolve()), phase_id)
        lock = None
        with type(self)._flush_locks_guard:
            lock = type(self)._flush_locks.setdefault(key, threading.Lock())
            type(self)._flush_lock_refs[key] = type(self)._flush_lock_refs.get(key, 0) + 1
        try:
            with lock:
                # Plain read for the snapshot (F39: no BEGIN IMMEDIATE
                # needed to read); ids are assigned+persisted under _tx
                # below before any emit (F36).
                conn = self._conn()
                try:
                    _state, pending = self._read_conn(conn, phase_id)
                finally:
                    conn.close()
                entries = self._parse_pending_entries(pending)
                if not entries:
                    return None
                if any(pid is None for pid, _p in entries):
                    conn = self._conn()
                    try:
                        with _tx(conn):
                            _cur, current = self._read_conn(conn, phase_id)
                            entries = [
                                (pid or uuid.uuid4().hex, p)
                                for pid, p in self._parse_pending_entries(current)]
                            conn.execute(
                                "UPDATE phase_state SET pending_emit_json=?"
                                " WHERE phase_id=?",
                                (self._dump_pending(entries), phase_id))
                    finally:
                        conn.close()
                from . import loop_contract

                last_ev: dict[str, Any] | None = None
                _dead: list[str] = []
                for entry_id, payload in entries:
                    ev = None
                    _err: SwarmError | None = None
                    for _try in range(3):  # F-16: bounded retries per entry
                        try:
                            ev = loop_contract.emit_transition(**payload)
                            _err = None
                            break
                        except SwarmError as exc:
                            _err = exc
                    if _err is not None:
                        # Keep the entry pending: the row already committed,
                        # so dead-lettering/raising would lose the audit
                        # event while the state change stands. The entry
                        # stays for redelivery; later entries still emit.
                        _dead.append(str(_err))
                        continue
                    if ev is None:
                        return last_ev
                    last_ev = ev
                    conn = self._conn()
                    try:
                        with _tx(conn):
                            _cur, current = self._read_conn(conn, phase_id)
                            remaining = self._parse_pending_entries(current)
                            # F36: remove by pending id, never by
                            # position/value — a cross-process flusher
                            # may already have removed this entry (then
                            # remove nothing), and identical payloads
                            # queued meanwhile carry different ids and
                            # stay pending until emitted.
                            for _i, (_pid, _p) in enumerate(remaining):
                                if _pid is not None and _pid == entry_id:
                                    del remaining[_i]
                                    break
                            conn.execute(
                                "UPDATE phase_state SET pending_emit_json=?"
                                " WHERE phase_id=?",
                                (self._dump_pending(remaining), phase_id))
                    finally:
                        conn.close()
                return last_ev
        finally:
            if lock is not None:
                with type(self)._flush_locks_guard:
                    refs = type(self)._flush_lock_refs.get(key, 0) - 1
                    if refs > 0:
                        type(self)._flush_lock_refs[key] = refs
                    else:
                        type(self)._flush_lock_refs.pop(key, None)
                        if type(self)._flush_locks.get(key) is lock:
                            type(self)._flush_locks.pop(key, None)

    def _pending_payload(self, phase_id: str, frm: str, to: str,
                         correlation_id: str, guards: list[str]) -> str:
        return json.dumps({
            "table": "swarm.workflow", "entity_kind": "phase", "entity_id": phase_id,
            "frm": frm, "to": to, "correlation_id": correlation_id,
            "phase_id": phase_id,
            "guards": guards, "state_dir": str(self.path.parent),
        })

    @staticmethod
    def _check_guards(verdict: str, state: dict[str, Any]) -> None:
        PhaseStateStore._check_hold_entries(state.get("holds"))
        resolved = _resolve_verdict(verdict)
        if resolved is None:
            raise SwarmError(ErrorCode.E_INPUT, f"unknown verdict {verdict!r}", field="verdict")
        verdict = resolved.value
        if verdict == "passed":
            digest = (state.get("evidence") or {}).get("verifier_digest")
            if not digest or not _HEX64_RE.match(str(digest)):
                raise SwarmError(ErrorCode.E_CONTRACT, "passed requires evidence.verifier_digest (64 hex)", field="evidence")
        if verdict == "passed_with_recorded_debt":
            debt = state.get("debt") or []
            if not debt:
                raise SwarmError(ErrorCode.E_CONTRACT, "passed_with_recorded_debt requires non-empty debt[]", field="debt")
            if any(d.get("accepted_by") != "user" for d in debt):
                raise SwarmError(ErrorCode.E_CONTRACT, "debt accepted_by must be 'user'", field="debt")
        if verdict == "human_needed":
            awaiting = state.get("awaiting") or {}
            if not awaiting.get("kind") or not awaiting.get("detail"):
                raise SwarmError(ErrorCode.E_CONTRACT, "human_needed requires awaiting{kind,detail}", field="awaiting")

    def apply_verdict(self, phase_id: str, verdict: PhaseVerdict | str, *,
                      correlation_id: str, evidence_digest: str | None = None,
                      ruling_ref: str | None = None, _from_transition: bool = False,
                      evidence_envelope: Any = None, evidence_attempt: Any = None,
                      **fields: Any) -> dict[str, Any]:
        """Single verdict-driven writer (U30): apply a Core PhaseVerdict to a
        phase via VERDICT_TO_PHASE_STATE, atomically in one transaction.
        Idempotent redelivery is validated, not blind: the required payload
        must be re-supplied and must match the stored row (missing/mismatched
        => E-CONTRACT); a matching redelivery returns the row unchanged and
        re-emits only a still-pending outbox event. §4.3
        LEGAL_TRANSITIONS + hold-exit ruling are enforced for every
        write (F4): a missing row's predecessor is the undiscussed
        default, so a fresh phase can only land via a legal edge from
        there (``_from_transition`` is accepted for compat)."""
        target = phase_state_for_verdict(verdict)
        resolved = _resolve_verdict(verdict)
        if resolved is None:
            raise SwarmError(ErrorCode.E_INPUT, f"unknown verdict {verdict!r}",
                             field="verdict")
        value = resolved.value
        _check_phase_id(phase_id)
        if not correlation_id:
            raise SwarmError(ErrorCode.E_INPUT, "correlation_id required", field="correlation_id")
        self._check_fields(fields)
        # F-62: a passed/passed_with_debt verdict requires a verified
        # signed evidence envelope bound to this phase, or owner mint
        # authority in this process - a format-only digest attests nothing.
        if value in ("passed", PhaseVerdict.PASSED_WITH_DEBT.value):
            _owner_ok = False
            if evidence_envelope is not None:
                from . import loop_contract as _lc

                _env_dig = evidence_envelope.get("verifier_digest") if isinstance(evidence_envelope, dict) else None
                if _lc.evidence_attested(evidence_envelope, entity_id=phase_id,
                                         attempt=evidence_attempt) and (
                        not evidence_digest or not _env_dig
                        or str(_env_dig).removeprefix("sha256:").lower()
                        == str(evidence_digest).removeprefix("sha256:").lower()):
                    _owner_ok = True
            if not _owner_ok:
                try:
                    from .loop_contract import _require_mint_authority as _rma

                    _rma()
                    # F-74: token==signing-key equality alone is
                    # self-attestable by any library caller setting both
                    # env vars; like _mint_evidence_attestation, also
                    # require a real (non-public-dev) configured key.
                    from . import envelope as _env

                    _owner_ok = (_env.signing_config_error() is None
                                 and _env.real_key_configured())
                except SwarmError:
                    _owner_ok = False
            if not _owner_ok:
                raise SwarmError(ErrorCode.E_POLICY,
                                 "passed verdict requires a verified signed evidence "
                                 "envelope or owner mint authority; a caller-supplied "
                                 "digest alone attests nothing", field="evidence")
        conn = self._conn()
        try:
            with _tx(conn):
                existing, pending = self._read_conn(conn, phase_id)
                current = existing if existing is not None else self._default_state(phase_id)
                # F16: compare canonically so a legacy/alias-seated row
                # (stage/verdict 'passed_with_debt') is recognised as the
                # same verdict on redelivery.
                _cur_v = _resolve_verdict(current["verdict"])
                if existing is not None and _canonical_stage(current["stage"]) == target \
                        and _cur_v is not None and _cur_v.value == value:
                    self._check_redelivery(current, fields, evidence_digest,
                                           ruling_ref, correlation_id)
                    outcome = current
                else:
                    # F4: no fresh-row bypass — a missing predecessor is
                    # the undiscussed default (``current`` above), and
                    # the legal-table/hold-exit checks apply from it.
                    from_state = _canonical_stage(current["stage"])
                    if (from_state, target) not in LEGAL_TRANSITIONS \
                            and not (existing is None and from_state == target):
                        raise SwarmError(ErrorCode.E_CONTRACT,
                                         f"illegal transition {from_state} -> {target}", field="to_stage")
                    if from_state in ("blocked_hold", "conflict_hold") and not ruling_ref:
                        raise SwarmError(ErrorCode.E_CONTRACT, "leaving hold requires ruling_ref", field="ruling_ref")
                    nxt = dict(current)
                    nxt.update(fields)
                    nxt["phase_id"] = phase_id
                    nxt["correlation_id"] = correlation_id
                    nxt["stage"] = target
                    nxt["verdict"] = value
                    if evidence_digest:
                        ev = dict(nxt.get("evidence") or {})
                        ev["verifier_digest"] = evidence_digest
                        nxt["evidence"] = ev
                    if ruling_ref:
                        ev = dict(nxt.get("evidence") or {})
                        ev["ruling_ref"] = ruling_ref
                        nxt["evidence"] = ev
                    # F7: guard payload must be supplied by this call, not
                    # inherited from the stored row (a digest/debt/awaiting
                    # planted on a pre-verdict row must not manufacture
                    # the verdict) — mirrors _check_redelivery.
                    if value == "passed" and not evidence_digest:
                        raise SwarmError(ErrorCode.E_CONTRACT,
                                         "passed requires evidence_digest", field="evidence")
                    if value == PhaseVerdict.PASSED_WITH_DEBT.value and "debt" not in fields:
                        raise SwarmError(ErrorCode.E_CONTRACT,
                                         "passed_with_recorded_debt requires debt", field="debt")
                    if value == "human_needed" and "awaiting" not in fields:
                        raise SwarmError(ErrorCode.E_CONTRACT,
                                         "human_needed requires awaiting", field="awaiting")
                    # F44/F45: never inherit unsupplied verdict payload
                    # from the pre-verdict row (planted debt/awaiting/
                    # holds/extra evidence would be canonised into this
                    # verdict and frozen by the verdict-parked fence).
                    # Only payload supplied by THIS call survives.
                    if "debt" not in fields:
                        nxt["debt"] = []
                    if "awaiting" not in fields:
                        nxt["awaiting"] = None
                    if "holds" not in fields:
                        nxt["holds"] = []
                    # F-54: preserve pre-verdict evidence keys other than
                    # the owner-written digest/ruling (e.g. unit states)
                    # instead of discarding them on a fresh verdict write.
                    _ev = {k: v for k, v in (current.get("evidence") or {}).items()
                           if k not in ("verifier_digest", "ruling_ref")}
                    if evidence_digest:
                        _ev["verifier_digest"] = evidence_digest
                    if ruling_ref:
                        _ev["ruling_ref"] = ruling_ref
                    nxt["evidence"] = _ev
                    nxt["updated_at"] = _now()
                    self._check_guards(value, nxt)
                    guards = []
                    if from_state in ("blocked_hold", "conflict_hold"):
                        guards.append("phase.hold-exit-requires-ruling")
                    if target == "passed":
                        guards.append("phase.evidence-digest-required")
                    self._insert_conn(conn, nxt, self._merge_pending(pending, self._pending_payload(
                        phase_id, from_state, target, correlation_id, guards)))
                    outcome = nxt
        finally:
            conn.close()
        # Emit the in-tx outbox event; a failure leaves it pending for the
        # next (validated) redelivery instead of losing it permanently.
        self._flush_pending(phase_id)
        return self.get_phase_state(phase_id) if outcome is not None else outcome

    def _check_redelivery(self, current: dict[str, Any], fields: dict[str, Any],
                          evidence_digest: str | None, ruling_ref: str | None,
                          correlation_id: str | None = None) -> None:
        """Validate an idempotent redelivery against the stored row: guards
        run on the merged candidate, required payload must be re-supplied,
        and any supplied value must match what is stored.

        F5: the redelivery must carry the stored correlation_id, and a
        verdict reached by leaving a hold (recorded as a stored
        evidence.ruling_ref) must re-supply that ruling_ref.
        F6: supplied evidence must equal the stored value strictly — a
        stored ``None`` matches nothing, never "anything passes"."""
        if correlation_id is not None and correlation_id != current.get("correlation_id"):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivered correlation_id does not match stored "
                             "verdict correlation", field="correlation_id")
        stored_ev = current.get("evidence") or {}
        if stored_ev.get("ruling_ref") and not ruling_ref:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivery of a hold-exit verdict requires "
                             "ruling_ref", field="ruling_ref")
        _resolved = _resolve_verdict(current["verdict"])
        value = _resolved.value if _resolved is not None else current["verdict"]
        candidate = dict(current)
        candidate.update(fields)
        # F-54: do not strip unsupplied stored payload on redelivery —
        # the stored row is the verdict of record; supplied values are
        # match-checked below and verdict-required payload is checked
        # explicitly. Stripping made stored rows un-redeliverable.
        if evidence_digest is not None:
            ev = dict(candidate.get("evidence") or {})
            ev["verifier_digest"] = evidence_digest
            candidate["evidence"] = ev
        if ruling_ref is not None:
            ev = dict(candidate.get("evidence") or {})
            ev["ruling_ref"] = ruling_ref
            candidate["evidence"] = ev
        self._check_guards(value, candidate)
        if value == "passed" and not evidence_digest:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivery of passed requires evidence_digest", field="evidence")
        if value == PhaseVerdict.PASSED_WITH_DEBT.value and "debt" not in fields:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivery of passed_with_recorded_debt requires debt", field="debt")
        if value == "human_needed" and "awaiting" not in fields:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivery of human_needed requires awaiting", field="awaiting")
        stored = current.get("evidence") or {}
        if evidence_digest is not None and stored.get("verifier_digest") != evidence_digest:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivered evidence_digest does not match stored verdict evidence",
                             field="evidence")
        if not evidence_digest and stored.get("verifier_digest") \
                and value in ("passed", PhaseVerdict.PASSED_WITH_DEBT.value):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivery requires the stored evidence_digest",
                             field="evidence")
        if ruling_ref is not None and stored.get("ruling_ref") != ruling_ref:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "redelivered ruling_ref does not match stored verdict evidence",
                             field="ruling_ref")
        # F-54: extra stored evidence keys (e.g. preserved unit states)
        # and unsupplied stored debt/awaiting/holds do not make a stored
        # row un-redeliverable; verdict-required payload re-supply is
        # enforced above and supplied values must match below.
        for key, val in fields.items():
            if current.get(key) != val:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"redelivered {key} does not match stored verdict payload",
                                 field=key)

    def transition_phase(self, phase_id: str, to_stage: str, *, correlation_id: str,
                         evidence_digest: str | None = None, ruling_ref: str | None = None,
                         evidence_envelope: Any = None, evidence_attempt: Any = None,
                         **fields: Any) -> dict[str, Any]:
        """Guarded transition (§4.3). Illegal (from,to) ⇒ E-CONTRACT.
        Leaving blocked_hold/conflict_hold requires ``ruling_ref``.
        Verdict transitions to passed require ``evidence_digest``."""
        _check_phase_id(phase_id)
        if not correlation_id:
            raise SwarmError(ErrorCode.E_INPUT, "correlation_id required", field="correlation_id")
        self._check_fields(fields)
        # U30/F17: every verdict label routes through the single verdict
        # writer. Verdict-as-state targets map via _STAGE_TO_VERDICT;
        # unverified/not_run park at their mapped stages
        # (verification/undiscussed) via apply_verdict too — seating
        # stage='unverified' in this own path would create a row at
        # neither its mapped stage nor a legal stage. F4: the
        # legal-table check also applies to fresh phases, from the
        # undiscussed default predecessor.
        verdict_for_stage = _STAGE_TO_VERDICT.get(to_stage)
        if verdict_for_stage is not None:
            return self.apply_verdict(phase_id, verdict_for_stage,
                                     correlation_id=correlation_id,
                                     evidence_digest=evidence_digest,
                                     ruling_ref=ruling_ref,
                                     evidence_envelope=evidence_envelope,
                                     evidence_attempt=evidence_attempt, **fields)
        _resolved_to = _resolve_verdict(to_stage)
        if _resolved_to is not None:
            return self.apply_verdict(phase_id, _resolved_to,
                                     correlation_id=correlation_id,
                                     evidence_digest=evidence_digest,
                                     ruling_ref=ruling_ref,
                                     evidence_envelope=evidence_envelope,
                                     evidence_attempt=evidence_attempt, **fields)
        # F14: the non-verdict own path is not a verdict writer — a
        # caller-supplied verifier digest here would be persisted on a
        # pre-verdict row and inherited by a later apply_verdict.
        if evidence_digest:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "evidence_digest is only accepted on verdict "
                             "transitions via apply_verdict", field="evidence")
        conn = self._conn()
        try:
            with _tx(conn):
                existing, pending = self._read_conn(conn, phase_id)
                current = existing if existing is not None else self._default_state(phase_id)
                # F25: canonicalise a legacy alias-seated stage so the
                # legal-edge and hold checks see the same stage as
                # apply_verdict/_check_put_fence.
                from_state = _canonical_stage(current["stage"])
                if (from_state, to_stage) not in LEGAL_TRANSITIONS:
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"illegal transition {from_state} -> {to_stage}", field="to_stage")
                if from_state in ("blocked_hold", "conflict_hold") and not ruling_ref:
                    raise SwarmError(ErrorCode.E_CONTRACT, "leaving hold requires ruling_ref", field="ruling_ref")
                # F37: a ruling_ref is only meaningful on a hold exit;
                # supplying one on any other non-verdict transition
                # plants provenance a later verdict would inherit.
                if ruling_ref and from_state not in ("blocked_hold", "conflict_hold"):
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     "ruling_ref is only accepted when leaving a hold",
                                     field="ruling_ref")
                nxt = dict(current)
                nxt.update(fields)
                if to_stage == "executing" and {
                        h.get("kind") for h in (nxt.get("holds") or [])
                        if isinstance(h, dict)} & {"held", "blocked_hold", "conflict_hold"}:
                    raise SwarmError(ErrorCode.E_CONTRACT, "held phase is never runnable", field="holds")
                nxt["phase_id"] = phase_id
                nxt["correlation_id"] = correlation_id
                nxt["stage"] = to_stage
                # F14: never carry a verifier digest on a non-verdict
                # transition — strip any inherited/stored one so it
                # cannot be inherited into a later passed verdict.
                ev = dict(nxt.get("evidence") or {})
                ev.pop("verifier_digest", None)
                # F37: likewise strip an inherited ruling_ref on the
                # non-verdict path (a ruling supplied here is set below,
                # hold exits only).
                ev.pop("ruling_ref", None)
                nxt["evidence"] = ev
                if ruling_ref:
                    ev = dict(nxt.get("evidence") or {})
                    ev["ruling_ref"] = ruling_ref
                    nxt["evidence"] = ev
                nxt["updated_at"] = _now()
                self._check_guards(nxt["verdict"], nxt)
                guards = []
                if from_state in ("blocked_hold", "conflict_hold"):
                    guards.append("phase.hold-exit-requires-ruling")
                if to_stage == "passed":
                    guards.append("phase.evidence-digest-required")
                self._insert_conn(conn, nxt, self._merge_pending(pending, self._pending_payload(
                    phase_id, from_state, to_stage, correlation_id, guards)))
        finally:
            conn.close()
        self._flush_pending(phase_id)
        return self.get_phase_state(phase_id)

    def list_phase_states(self) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT * FROM phase_state ORDER BY phase_id").fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    # -- STATE.md file (StateFilePort) ------------------------------------
    def read_state(self, path: str | Path) -> dict[str, Any]:
        text = Path(path).read_text(encoding="utf-8")
        front, body = parse_frontmatter(text)
        front["__body__"] = body
        return front

    def write_state(self, path: str | Path, frontmatter: dict[str, Any]) -> None:
        """Atomic publish via write_text_atomic (single-writer, §6.1)."""
        front = dict(frontmatter)
        body = front.pop("__body__", "")
        front.setdefault("last_updated", _now())
        write_text_atomic(Path(path), serialize_state_md(front, body))

    def state_md_path(self, root: str | Path | None = None) -> Path:
        return Path(root or ".") / ".planning" / "STATE.md"
