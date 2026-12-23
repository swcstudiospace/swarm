#!/usr/bin/env python3
"""Continuum adapter for Swarm (agent-swarm) — Wave 4 conversion.

Implements the SHARED GSPL->Continuum contract (vendored beside this
file as gspl_continuum_contract.json/.md, contract 1.0.0, kernel spec
1.0.0, phase machine 1.1.0) for the Swarm face:

  * Phase State Store (swarm/phase_state_store.py) — one kernel node
    per (correlation, phase): graph 'swarm-phases-' + sanitised
    correlation_id, node 'phase-' + sanitised phase_id.
  * TaskStore (swarm/taskstore.py) — one kernel node per task:
    graph 'swarm-tasks-' + sanitised correlation_id, node
    'task-' + sanitised task_id.

Mapping (contract state_map + event_rules; kernel/adapters/swarm.md
semantics as summarised in the contract MD):

  * proposed stages (undiscussed / not_run) create the node; the first
    move into a working stage is ACTIVATE.
  * Moves wholly inside kernel 'active' are documented no-ops.
  * human_needed is GATE (question = awaiting.kind + ': ' + detail);
    human_needed -> verification is GATE_APPROVE; human_needed ->
    gaps_found/failed is GATE_REJECT.
  * passed / passed_with_recorded_debt are LAND, only behind a
    continuum receipt seeded first from the verifier digest (guard G1);
    the debt receipt also cites debt[] with accepted_by='user'.
  * blocked_hold / conflict_hold entry is BLOCK (origin = the node's
    current kernel state, recorded by the machine); exit carrying a
    ruling_ref seeds a ruling receipt, then RESUME, with the
    ledger:// ref recorded in the RESUME transition's note.
  * gaps_found from verification is HOLD 'rework: gaps_found';
    gaps_found from a working state is HOLD 'verdict: gaps_found';
    failed is HOLD 'verdict: failed'. Re-entry gaps_found->verification
    or failed->executing is REPROPOSE then ACTIVATE (a recorded scope
    reset, never a cycle).
  * Holds-list changes while the stage is unchanged: a new
    blocked_hold/conflict_hold kind is BLOCK, any other new hold kind
    is HOLD, and all holds cleared while the node is held is RESUME.

Tasks (hook in TaskStore.transition, post-commit): CREATED creates
the node; CLAIMED/IN_PROGRESS from PLANNED/CREATED is ACTIVATE;
IN_REVIEW is a no-op; CHANGES_REQUESTED is HOLD 'rework';
IN_PROGRESS from CHANGES_REQUESTED is REPROPOSE + ACTIVATE;
ESCALATED is GATE (question = reason); BLOCKED is BLOCK;
FAILED/RETRY/CANCELLED is HOLD (reason = target state); APPROVED is
LAND behind a receipt seeded from the task's signed gate verdicts;
DONE is LAND behind a receipt seeded from the task's recorded
result/verdicts — when nothing resolvable exists the adapter records a
refusal in the adapter log instead of landing.

Mirror discipline: every mirror goes through continuum_bridge.mjs
(kernel driver discipline, SPEC 6). Mirror failures NEVER raise into
the local transition: the pending mirror is appended to
<swarm_dir>/continuum-outbox.jsonl (store-and-forward; flush_outbox()
replays it) and refusals are recorded, never mirrored.

Mirroring is off unless SWARM_CONTINUUM_MIRROR=1. It needs node with the
vendored phase machine (no xstate dependency), bendsql and
a python with nats-py on the host.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
BRIDGE = HERE / "continuum_bridge.mjs"
CONTRACT_JSON = HERE / "gspl_continuum_contract.json"
OWNER_PHASE = "swarm-phase-store"
OWNER_TASK = "swarm-taskstore"

# --- contract state map (gspl_continuum_contract.json state_map) --------
# Byte-identical semantics to the vendored contract; the unit tests
# assert this table equals the contract's Swarm-relevant entries.

STATE_MAP: dict[str, str] = {
    "undiscussed": "proposed",
    "not_run": "proposed",
    "discussing": "active",
    "discussed": "active",
    "planning": "active",
    "planned": "active",
    "executing": "active",
    "verification": "active",
    "human_needed": "gated",
    "blocked_hold": "held",
    "conflict_hold": "held",
    "gaps_found": "held",
    "failed": "held",
    "held": "held",
    "paused_user_choice": "held",
    "passed": "landed",
    "passed_with_recorded_debt": "landed",
}

#: Every stage/verdict/hold value in the Swarm vocabulary (scheduler_ports
#: WorkflowStage + PhaseVerdict + HoldKind + the verdict-as-state and
#: hold-as-state values LEGAL_TRANSITIONS names). Unknown values are
#: refused loudly by kernel_state_for().
PHASE_VOCABULARY: frozenset[str] = frozenset(STATE_MAP) | {"done-hold"}

#: done-hold is a WorkflowStage parking value with no contract entry of
#: its own; it is a hold in substance (never runnable) and maps to held.
STATE_MAP["done-hold"] = "held"

HOLD_STAGES = ("blocked_hold", "conflict_hold")
BLOCK_HOLD_KINDS = ("blocked_hold", "conflict_hold")

# --- task mapping --------------------------------------------------------

TASK_STATE_MAP: dict[str, str] = {
    "CREATED": "proposed",
    "VALIDATED": "proposed",
    "PLANNED": "proposed",
    "CLAIMED": "active",
    "IN_PROGRESS": "active",
    "IN_REVIEW": "active",
    "CHANGES_REQUESTED": "held",
    "ESCALATED": "gated",
    "BLOCKED": "held",
    "FAILED": "held",
    "RETRY": "held",
    "CANCELLED": "held",
    "APPROVED": "landed",
    "DONE": "landed",
}


def kernel_state_for(stage: str) -> str:
    """Contract kernel state for a Swarm stage/verdict/hold value.

    Raises ValueError for a value outside the contract vocabulary —
    unknown values are refused loudly, never silently mapped.
    """
    try:
        return STATE_MAP[stage]
    except KeyError:
        raise ValueError(f"unmapped Swarm phase value {stage!r}") from None


def task_kernel_state_for(state: str) -> str:
    try:
        return TASK_STATE_MAP[state]
    except KeyError:
        raise ValueError(f"unmapped Swarm task state {state!r}") from None


# --- node identity ---------------------------------------------------------

def sanitise(part: str) -> str:
    """Injective node-id encoding (flow taxonomy).

    Alphanumerics pass through; every other character (including '-',
    '.', whitespace, '/', NATS '*' and '>') is encoded as -<4-hex>-,
    so distinct parts (14.4 / '14 4' / 14-4 / '14/4') never collide.
    """
    out = []
    for ch in str(part):
        out.append(ch if ch.isalnum() and ch.isascii() else f"-{ord(ch):04x}-")
    return "".join(out) or "-0000-"


def phase_node_id(correlation_id: str, phase_id: str) -> str:
    return (f"swarm-phases-{sanitise(correlation_id)}"
            f"/phase-{sanitise(phase_id)}")


def task_node_id(correlation_id: str, task_id: str) -> str:
    return (f"swarm-tasks-{sanitise(correlation_id)}"
            f"/task-{sanitise(task_id)}")


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _valid_digest(value: Any) -> bool:
    """A verifier digest is evidence only as exactly 64 lowercase hex."""
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _debt_accepted(row: dict) -> bool:
    """passed_with_recorded_debt needs non-empty debt, every entry
    accepted_by='user' (the PhaseStateStore guard, re-checked here so
    the mirror never claims user acceptance it did not inspect)."""
    debt = row.get("debt") or []
    return bool(debt) and all(
        isinstance(d, dict) and d.get("accepted_by") == "user" for d in debt)


def _evidence_of(row: dict) -> dict:
    ev = row.get("evidence")
    return ev if isinstance(ev, dict) else {}


_APPROVAL_RE = re.compile(
    r"^ledger://receipts/[A-Za-z0-9][A-Za-z0-9._-]*$")
_RULING_REF_RE = re.compile(
    r"^ledger://receipts/[A-Za-z0-9][A-Za-z0-9._-]*$")
_APPROVAL_BLOCKLIST = frozenset(
    {"approved", "approve", "approval", "human", "user", "yes", "true"})


def _valid_ruling_ref(value: Any) -> bool:
    """Shape check for a ruling_ref cited on a hold exit: only a
    pre-existing ledger receipt ref counts (F-3). A bare token invented
    by the transitioning caller ('ruling-2026-001') is never seeded into
    a receipt by the adapter and then treated as its own approval."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    return bool(_RULING_REF_RE.match(v)) and v.lower() not in _APPROVAL_BLOCKLIST


def _valid_approval_marker(value: Any) -> bool:
    """An approval marker counts only as a ledger receipt ref. Bare
    token-shaped strings (invented 'ruling-2026-001', 'aaaaaaaa') from
    a caller-controlled row never manufacture human approval (F-6);
    resolution of the receipt is checked separately."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    return bool(_APPROVAL_RE.match(v)) and v.lower() not in _APPROVAL_BLOCKLIST


def _resolved_approval_marker(value: Any, correlation_id: str = "",
                              subject: str = "", node: str = "") -> str:
    """The marker iff it is a ledger ref that resolves to a real
    receipt row bound to this correlation/subject (fail closed when
    the plane cannot be reached). A receipt issued for a different
    phase/task/correlation never counts for this node."""
    if not _valid_approval_marker(value):
        return ""
    v = str(value).strip()
    return v if _receipt_resolves(v, correlation_id, subject, node) else ""


def _raw_values(sources: Any) -> set[str]:
    out: set[str] = set()
    for src in sources:
        if isinstance(src, dict):
            for v in src.values():
                if isinstance(v, str) and v.strip():
                    out.add(v.strip())
    return out


def _phase_approval_markers(from_row: dict, to_row: dict,
                            ruling_ref: str | None) -> list[str]:
    """All distinct resolving approval markers newly presented by this
    transition, in key order (F-6). A ref already present on the
    from-row is a prior-episode receipt persisted in the row: it must
    never re-approve a re-gated node (F-1), so only the delta counts."""
    ev = _evidence_of(to_row)
    prior = _raw_values([_evidence_of(from_row), from_row])
    corr = to_row.get("correlation_id") or from_row.get("correlation_id") or ""
    subject = str(to_row.get("phase_id") or from_row.get("phase_id") or "")
    node = phase_node_id(str(corr), subject)
    out: list[str] = []
    for key in ("ruling_ref", "gate_approval", "approval_ref",
                "approved_by", "human_approval"):
        marker = _resolved_approval_marker(ev.get(key), str(corr), subject, node)
        if marker and marker not in out and marker not in prior:
            out.append(marker)
    marker = _resolved_approval_marker(ruling_ref, str(corr), subject, node)
    if marker and marker not in out and marker not in prior:
        out.append(marker)
    return out


def _phase_approval_marker(from_row: dict, to_row: dict,
                           ruling_ref: str | None, *, exclude=frozenset()) -> str:
    """First resolving approval marker not in `exclude` (F-6 fall-through)."""
    for marker in _phase_approval_markers(from_row, to_row, ruling_ref):
        if marker not in exclude:
            return marker
    return ""


def _task_approval_markers(before: dict, after: dict) -> list[str]:
    """All distinct resolving approval markers newly presented by this
    transition, in order (F-6). Refs already on the before-row are
    prior-episode receipts and never count again (F-1)."""
    corr = str(after.get("correlation_id") or before.get("correlation_id") or "")
    subject = str(after.get("task_id") or before.get("task_id") or "")
    node = task_node_id(corr, subject)
    prior = _raw_values([before.get("notes_json") or {}, before])
    out: list[str] = []
    for source in (after.get("notes_json") or {}, after):
        if not isinstance(source, dict):
            continue
        for key in ("ruling_ref", "gate_approval", "approval_ref",
                    "approved_by", "human_approval"):
            marker = _resolved_approval_marker(source.get(key), corr, subject, node)
            if marker and marker not in out and marker not in prior:
                out.append(marker)
    return out


def _task_approval_marker(before: dict, after: dict, *, exclude=frozenset()) -> str:
    """First resolving marker not in `exclude` (F-6 fall-through)."""
    for marker in _task_approval_markers(before, after):
        if marker not in exclude:
            return marker
    return ""


# --- persistent consumed approvals (F-3) -----------------------------------

def _persisted_consumed_approvals(node: str, outbox_dir: Any = None) -> set[str]:
    """Approval refs already consumed for this node in prior invocations
    (continuum-consumed-approvals.jsonl beside the outbox)."""
    out: set[str] = set()
    try:
        path = (Path(outbox_dir) if outbox_dir else _swarm_dir()) / "continuum-consumed-approvals.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("node_id") == node and rec.get("approval_ref"):
                    out.add(str(rec["approval_ref"]))
    except OSError:
        pass
    return out


def _record_consumed_approval(node: str, ref: str, outbox_dir: Any = None) -> None:
    try:
        path = _outbox_path(outbox_dir).parent / "continuum-consumed-approvals.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"node_id": node, "approval_ref": ref, "at": _now()}) + "\n")
    except OSError:
        pass


# --- pure event planning -----------------------------------------------------
#
# next_phase_event / next_task_event answer ONE question: given the
# node's current kernel state and the local (from -> to) transition,
# what single kernel event moves the node toward the target kernel
# state? They return:
#   {"event": {...}}          drive this event next
#   {"land": True}            seed the receipt, then LAND
#   {"done": True, "why":...} nothing (more) to drive
# The mirror loops call them repeatedly (max ~6 steps), re-reading the
# node state after each driven event, so origin-dependent paths
# (RESUME returning to gated, etc.) resolve from the machine's truth.

def _gate_question(row: dict | None) -> str:
    awaiting = (row or {}).get("awaiting") or {}
    kind = awaiting.get("kind", "")
    detail = awaiting.get("detail", "")
    return f"{kind}: {detail}" if (kind or detail) else "human decision required"


def _hold_reason(from_stage: str, to_stage: str) -> str:
    if to_stage == "gaps_found":
        return ("rework: gaps_found" if from_stage == "verification"
                else "verdict: gaps_found")
    if to_stage == "failed":
        return "verdict: failed"
    return f"hold: {to_stage}"


def next_phase_event(kernel_state: str, from_row: dict, to_row: dict) -> dict:
    """One step of the phase drive-toward plan (pure)."""
    from_stage = from_row.get("stage", "")
    to_stage = to_row.get("stage", "")
    if from_stage not in STATE_MAP:
        raise ValueError(f"unmapped Swarm phase value {from_stage!r}")
    if to_stage not in STATE_MAP:
        raise ValueError(f"unmapped Swarm phase value {to_stage!r}")
    target = STATE_MAP[to_stage]
    K = kernel_state

    if target == "landed":
        if K == "landed":
            return {"done": True, "why": "already landed"}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "gated":
            return {"event": {"type": "GATE_APPROVE",
                              "note": "gate resolved before landing"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"land": True}

    if to_stage in BLOCK_HOLD_KINDS:
        if K in ("active", "gated"):
            return {"event": {"type": "BLOCK",
                              "reason": f"{to_stage} (stage entered)"}}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        return {"done": True, "why": "node already held"}

    if target == "held":
        # GATE_REJECT only for a rejection out of human_needed.
        if from_stage == "human_needed" and to_stage in ("gaps_found", "failed"):
            if K == "gated":
                return {"event": {"type": "GATE_REJECT",
                                  "reason": _hold_reason(from_stage, to_stage)}}
            if K == "proposed":
                return {"event": {"type": "ACTIVATE"}}
            if K == "active":
                return {"event": {"type": "GATE",
                                  "question": _gate_question(from_row)}}
            return {"done": True, "why": "node already held"}
        if K in ("active", "gated"):
            return {"event": {"type": "HOLD",
                              "reason": _hold_reason(from_stage, to_stage)}}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        return {"done": True, "why": "node already held"}

    if target == "gated":  # to human_needed
        if K == "active":
            return {"event": {"type": "GATE",
                              "question": _gate_question(to_row)}}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"done": True, "why": "node already gated"}

    if target == "active":
        # Rework re-entry: a held verdict state re-entering work is a
        # recorded scope reset — REPROPOSE then ACTIVATE.
        if (from_stage, to_stage) in (("gaps_found", "verification"),
                                      ("failed", "executing")):
            if K == "held":
                return {"event": {"type": "REPROPOSE",
                                  "note": f"rework re-entry {from_stage} -> {to_stage}"}}
            if K == "proposed":
                return {"event": {"type": "ACTIVATE"}}
            return {"done": True, "why": "re-entry complete"}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "gated":
            return {"event": {"type": "GATE_APPROVE",
                              "note": "human decision recorded"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"done": True,
                "why": f"intra-active move {from_stage} -> {to_stage} "
                       f"(documented no-op at kernel granularity)"}

    # target == proposed: arriving at a fresh phase / not_run — creation
    # is the whole mirror, no kernel event exists for it.
    return {"done": True, "why": "proposed is creation, not an event"}


def next_task_event(kernel_state: str, before: dict, after: dict,
                    *, reason: str = "") -> dict:
    """One step of the task drive-toward plan (pure)."""
    from_state = before.get("state", "")
    to_state = after.get("state", "")
    if from_state not in TASK_STATE_MAP:
        raise ValueError(f"unmapped Swarm task state {from_state!r}")
    if to_state not in TASK_STATE_MAP:
        raise ValueError(f"unmapped Swarm task state {to_state!r}")
    target = TASK_STATE_MAP[to_state]
    K = kernel_state

    if target == "landed":
        if K == "landed":
            return {"done": True, "why": "already landed"}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "gated":
            return {"event": {"type": "GATE_APPROVE",
                              "note": "escalation resolved before landing"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"land": True}

    if target == "gated":  # ESCALATED
        if K == "active":
            return {"event": {"type": "GATE",
                              "question": reason or "escalated"}}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"done": True, "why": "node already gated"}

    if target == "held":
        if K in ("active", "gated"):
            if to_state == "BLOCKED":
                return {"event": {"type": "BLOCK",
                                  "reason": reason or "blocked"}}
            hold_reason = ("rework" if to_state == "CHANGES_REQUESTED"
                           else to_state)
            return {"event": {"type": "HOLD", "reason": hold_reason}}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        return {"done": True, "why": "node already held"}

    if target == "active":
        if (from_state, to_state) == ("CHANGES_REQUESTED", "IN_PROGRESS"):
            if K == "held":
                return {"event": {"type": "REPROPOSE",
                                  "note": "rework re-entry CHANGES_REQUESTED -> IN_PROGRESS"}}
            if K == "proposed":
                return {"event": {"type": "ACTIVATE"}}
            return {"done": True, "why": "re-entry complete"}
        if to_state == "IN_REVIEW":
            return {"done": True,
                    "why": "IN_REVIEW is a no-op at kernel granularity"}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "gated":
            return {"event": {"type": "GATE_APPROVE",
                              "note": "escalation resolved"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"done": True,
                "why": f"intra-active move {from_state} -> {to_state} "
                       f"(documented no-op at kernel granularity)"}

    return {"done": True, "why": "proposed is creation, not an event"}


def holds_change_events(kernel_state: str, from_row: dict,
                        to_row: dict) -> list[dict]:
    """Kernel events for a holds-list change at an unchanged stage.

    New blocked_hold/conflict_hold kind -> BLOCK; any other new hold
    kind -> HOLD; all holds cleared while the node is held -> RESUME.
    Returns a list of event dicts (possibly empty). Pure.
    """
    def kinds(row: dict) -> set[str]:
        out = set()
        for hold in row.get("holds") or []:
            kind = hold.get("kind") if isinstance(hold, dict) else str(hold)
            if kind:
                out.add(kind)
        return out

    before_kinds, after_kinds = kinds(from_row), kinds(to_row)
    new_kinds = after_kinds - before_kinds
    events: list[dict] = []
    if kernel_state == "proposed" and new_kinds:
        # Freshly created node: ACTIVATE first (replanning then yields
        # BLOCK/HOLD from active); proposed itself refuses holds (F-5).
        events.append({"type": "ACTIVATE"})
    if kernel_state in ("active", "gated") and new_kinds:
        # One event records ALL simultaneously added holds: after the
        # first BLOCK/HOLD the node is held and the machine refuses a
        # second, so per-kind events would silently drop the rest.
        joined = ", ".join(sorted(new_kinds))
        ev_type = "BLOCK" if new_kinds & set(BLOCK_HOLD_KINDS) else "HOLD"
        events.append({"type": ev_type, "reason": f"hold added: {joined}"})
    if before_kinds and not after_kinds and kernel_state == "held":
        events.append({"type": "RESUME"})
    return events


# --- plumbing ---------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mirroring_enabled() -> bool:
    return os.environ.get("SWARM_CONTINUUM_MIRROR") == "1"


def _swarm_dir() -> Path:
    env = os.environ.get("SWARM_DIR")
    if env:
        return Path(env)
    try:
        from .paths import swarm_dir
        return swarm_dir()
    except Exception:
        return HERE.parent / ".swarm"


def _trusted_land_db() -> Path:
    """Canonical store for LAND/episode binding (F-2): the operator-pinned
    SWARM_CONTINUUM_TRUSTED_STORE when set, else paths.swarm_dir() computed
    WITHOUT the invoker-controlled SWARM_DIR env (a drive_event caller must
    not repoint episode binding at a scratch DB it planted)."""
    env_store = os.environ.get("SWARM_CONTINUUM_TRUSTED_STORE") or ""
    if env_store:
        return Path(env_store).expanduser()
    # F-5: never mutate os.environ (concurrent threads observe SWARM_DIR);
    # resolve with env_val=None so invoker SWARM_DIR is ignored outright.
    try:
        from .paths import _resolve
        return _resolve(None, str(HERE.parent)) / "tasks.db"
    except Exception:
        return HERE.parent / ".swarm" / "tasks.db"


def _outbox_path(outbox_dir: Path | None = None) -> Path:
    return (outbox_dir or _swarm_dir()) / "continuum-outbox.jsonl"


def _adapter_log(entry: dict, outbox_dir: Path | None = None) -> None:
    """Append to the adapter log (refusals and notable no-lands)."""
    try:
        path = (outbox_dir or _swarm_dir()) / "continuum-adapter-log.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**entry, "at": _now()}) + "\n")
    except OSError:
        pass


class BridgeError(RuntimeError):
    """The bridge subprocess failed (plane unreachable, bad output...)."""


_TOOL_TOKEN_ENVS = {
    "CONTINUUM_PHASE_VERIFIER_TOKEN":
        "CONTINUUM_BRIDGE_CALLER_PHASE_VERIFIER_TOKEN",
    "CONTINUUM_TASK_VERDICT_TOKEN":
        "CONTINUUM_BRIDGE_CALLER_TASK_VERDICT_TOKEN",
    "CONTINUUM_RULING_TOKEN":
        "CONTINUUM_BRIDGE_CALLER_RULING_TOKEN",
}


def _bridge(args: list[str], timeout: int = 60) -> tuple[int, dict, str]:
    env = dict(os.environ)
    # Never pop os.environ: this process is long-lived and one mirror
    # drive makes many bridge calls; consuming the token on the first
    # call starved every later create/step/seed in the same process.
    # F-1: the bridge reads EXPECTED secrets only from operator token
    # files; this adapter (inside the trusted swarm process) presents
    # caller tokens only. Never set CONTINUUM_BRIDGE_TOKEN (the expected
    # name) in the child env -- a direct invoker could do the same.
    def _caller_token(caller_name: str, legacy_name: str) -> str:
        v = os.environ.get(caller_name) or os.environ.get(legacy_name) or ""
        if v:
            return v
        return ""  # F-1/F-6: env caller token only; never read expected-secret token files
    env.pop("CONTINUUM_BRIDGE_TOKEN", None)
    # F-2: never forward invoker-controlled expected-secret LOCATIONS;
    # the bridge pins them to the operator's passwd home. Strip every
    # location override so a caller cannot point the expected files at
    # files it wrote (HOME is likewise reset to the passwd home).
    env.pop("SWARM_DIR", None)  # F-2: bridge/local-check never follow invoker SWARM_DIR; canonical store is pinned via _trusted_land_db
    env.pop("SWARM_CONTINUUM_TRUSTED_STORE", None)  # F-2: invoker must not pin the bridge/local-check store to a planted DB
    # F-1: never forward invoker-controlled executable/credential-path env;
    # the bridge pins bendsql/python/publisher/pass/token-file/ledger DB.
    for _n in ("CONTINUUM_BENDSQL", "CONTINUUM_PYTHON", "CONTINUUM_PUBLISH_PY",
               "CONTINUUM_PASS_FILE", "CONTINUUM_NATS_TOKEN_FILE",
               "CONTINUUM_NATS_CONF", "CONTINUUM_NATS_URL",
               "CONTINUUM_LEDGER_DB"):
        env.pop(_n, None)
    env.pop("CONTINUUM_BRIDGE_TEST_SECRETS", None)
    env.pop("CONTINUUM_SECRETS_DIR", None)
    for _n in ("CONTINUUM_BRIDGE_TOKEN_FILE",
               "CONTINUUM_PHASE_VERIFIER_TOKEN_FILE",
               "CONTINUUM_TASK_VERDICT_TOKEN_FILE",
               "CONTINUUM_RULING_TOKEN_FILE",
               "CONTINUUM_OWNER_TOKEN_FILE"):
        env.pop(_n, None)
    try:
        import pwd as _pwd
        env["HOME"] = _pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        pass
    for _n in _TOOL_TOKEN_ENVS:
        env.pop(_n, None)
    caller = _caller_token("CONTINUUM_BRIDGE_CALLER_TOKEN", "CONTINUUM_BRIDGE_TOKEN")
    if caller:
        env["CONTINUUM_BRIDGE_CALLER_TOKEN"] = caller
    else:
        env.pop("CONTINUUM_BRIDGE_CALLER_TOKEN", None)
    # F-1/F-2: never forward per-tool verifier/verdict caller tokens —
    # the adapter must not be able to seed its own LAND evidence.
    for _src_name, _caller_name in _TOOL_TOKEN_ENVS.items():
        env.pop(_src_name, None)
        env.pop(_caller_name, None)
    # F-6: forward only the per-owner caller token (adapter is the owner).
    _owner_tok = os.environ.get("CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN") or ""
    if _owner_tok:
        env["CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN"] = _owner_tok
    else:
        env.pop("CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN", None)
    try:
        proc = subprocess.run(
            ["node", str(BRIDGE), *args],
            capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:  # node missing, timeout, ...
        raise BridgeError(f"bridge invocation failed: {exc}") from exc
    out = proc.stdout.strip()
    try:
        payload = json.loads(out) if out else {}
    except ValueError:
        payload = {"raw": out}
    return proc.returncode, payload, proc.stderr.strip()


def _bridge_create(node_id: str, title: str, owner: str) -> dict:
    code, payload, err = _bridge(["create", node_id, title, owner])
    if code != 0:
        raise BridgeError(f"bridge create failed ({code}): {err or payload}")
    return payload


def _bridge_step(node_id: str, title: str, owner: str, event: dict) -> dict:
    fd, tmp = tempfile.mkstemp(suffix=".json", prefix="swarm-continuum-event-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(event, handle)
        code, payload, err = _bridge(["step", node_id, title, owner, tmp])
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if code == 3 and payload.get("refused"):
        return {"mirrored": False, "refused": True,
                "why": payload.get("why", "")}
    if code != 0:
        raise BridgeError(f"bridge step failed ({code}): {err or payload}")
    return {"mirrored": True, **payload}


def seed_receipt(receipt_id: str, tool: str, outcome: str, detail: str,
                 correlation: str = "") -> dict:
    # F-1/F-2: disabled in-process. The adapter never mints verifier
    # receipts it then cites as independent LAND evidence; the
    # independent verifier writes receipts outside this process.
    raise BridgeError("seed_receipt disabled in adapter: receipts must be pre-existing independent evidence")


def node_state(node_id: str) -> dict:
    """Current snapshot summary; {"exists": False} when unknown or the
    plane cannot be reached (never raises)."""
    try:
        code, payload, _err = _bridge(["state", node_id])
    except Exception:
        return {"exists": False, "node_id": node_id}
    if code != 0:
        return {"exists": False, "node_id": node_id}
    return payload


def _receipt_resolves(marker: str, correlation_id: str = "",
                      subject: str = "", node: str = "") -> bool:
    """True iff the plane reports this receipt resolves as APPROVAL
    evidence bound to `correlation_id`/`subject`: a pre-existing
    human/external ruling receipt for this phase/task, never a receipt
    the adapter seeded itself and never one issued for another node.
    Correlation is also re-checked here from the receipt payload
    (defence in depth if a bridge omits the server-side binding).
    Fail closed on any bridge error.
    """
    m = re.match(r"^ledger://receipts/(.+)$", marker or "")
    if not m:
        return False
    if not correlation_id:
        return False  # fail closed: unbound receipts never approve (F-1)
    try:
        # F-2: pass the node so the bridge applies its crash-replay
        # exemption (consumed only by this node's matching last ledger
        # row); the blanket consumed rejection below then only applies
        # to unbound checks, never blocking snapshot-vs-ledger reconcile.
        code, payload, _err = _bridge(
            ["receipt", m.group(1), correlation_id, subject, node])
    except Exception:
        return False
    if not (code == 0 and payload.get("approval_resolves") is True):
        return False
    if payload.get("consumed") is True:
        # F-4: fail closed on single-use even when a node is supplied;
        # only a crash-replay consumed solely by THIS node may pass,
        # and the bridge's node-scoped approval check enforces timing.
        if not node or set(payload.get("consumed_nodes") or []) != {node}:
            return False
    return payload.get("correlation") == correlation_id


def _land_receipt_resolves(receipt_id: str, node: str = "") -> bool:
    """True iff a receipt id resolves as LAND evidence under the bridge
    verifier rules (F-4), bound to `node` when given (F-1/F-2: subject
    binding plus the crash-replay exemption). Used for phase LAND, whose
    receipt must be seeded by an independent verifier writer, never by
    this adapter from the row it is mirroring. Fail closed on error."""
    if not receipt_id:
        return False
    try:
        code, payload, _err = _bridge(["receipt", receipt_id, "", "", node, "LAND"])
    except Exception:
        return False
    return code == 0 and payload.get("resolves") is True


def _phase_land_receipt(receipt_id: str, corr: str, node: str = "") -> dict | None:
    """Pre-existing independent phase-verifier receipt payload (F-3):
    resolves (subject/digest-bound to `node`), is tool/caller
    swarm-phase-verifier, bound to corr."""
    if not receipt_id:
        return None
    try:
        code, payload, _err = _bridge(["receipt", receipt_id, corr, "", node, "LAND"])
    except Exception:
        return None
    if code != 0 or not isinstance(payload, dict) or payload.get("resolves") is not True:
        return None
    if payload.get("tool") != "swarm-phase-verifier" or payload.get("caller") != "swarm-phase-verifier":
        return None
    if corr and payload.get("correlation") != corr:
        return None
    return payload


def _state_from_payload(payload: Any) -> dict | None:
    """Kernel state carried by a bridge create/step payload, if any.
    Create restores existing nodes at their real state (F-3); step
    returns the post-transition state, avoiding a stale re-read."""
    if isinstance(payload, dict):
        state = payload.get("state")
        if isinstance(state, str) and state:
            return {"exists": True, "state": state}
        rec = payload.get("record")
        if isinstance(rec, dict) and isinstance(rec.get("to"), str) \
                and rec["to"]:
            return {"exists": True, "state": rec["to"]}
    return None


def _state_after_step(result: Any, node_id: str) -> dict | None:
    """Post-step state: step payload first, then a fresh re-read;
    None (caller keeps prior state) when neither is usable."""
    state = _state_from_payload(result)
    if state is not None:
        return state
    cur = node_state(node_id)
    return cur if cur.get("exists") and cur.get("state") else None


def board(prefix: str) -> list[dict]:
    code, payload, err = _bridge(["board", prefix])
    if code != 0:
        raise BridgeError(f"bridge board failed ({code}): {err or payload}")
    return payload.get("results", [])


def _drive_land_bound(node_id: str, receipt_id: str) -> bool:
    """F-3: direct LAND must bind to the CURRENT episode exactly as the
    mirrors do — the committed phase row's verifier_digest (phases) or
    the current transition's verified envelope digests / verdicts_since
    / attempt binding (tasks) — never merely a self-consistent receipt
    minted for an earlier episode of the same node/correlation."""
    _g, _, _seg = str(node_id).partition("/")
    _desan = lambda s: re.sub(r"-([0-9a-f]{4})-",
                              lambda m: chr(int(m.group(1), 16)), s or "")
    _is_phase = _g.startswith("swarm-phases-")
    _is_task = _g.startswith("swarm-tasks-")
    if not (_is_phase or _is_task):
        return _land_receipt_resolves(receipt_id, node_id)
    _corr_san = _g[len("swarm-phases-"):] if _is_phase else _g[len("swarm-tasks-"):]
    _corr, _subj = _desan(_corr_san), _desan(re.sub(r"^(phase|task)-", "", _seg))
    db = _trusted_land_db()  # F-2: pinned canonical store, never SWARM_DIR
    try:
        if _is_phase:
            cur = _reread_phase_row(db, {"phase_id": _subj,
                                         "correlation_id": _corr})
            if cur is None:
                return False
            # F-4: same guards _mirror_phase enforces before LAND.
            if cur.get("stage") not in ("passed",
                                        "passed_with_recorded_debt"):
                return False
            if cur.get("stage") == "passed_with_recorded_debt" \
                    and not _debt_accepted(cur):
                return False
            digest = (_evidence_of(cur)).get("verifier_digest")
            if not _valid_digest(digest):
                return False
            exp, _d = _phase_receipt(cur, str(digest))
            if receipt_id != exp:
                return False
            lr = _phase_land_receipt(receipt_id, _corr, node_id)
            if lr is None or str(digest) not in str(lr.get("detail") or ""):
                return False
            if cur.get("stage") == "passed_with_recorded_debt":
                _norm = re.sub(r"[\s\"']", "",
                               str(lr.get("detail") or "")).lower()
                if "accepted_by=user" not in _norm:
                    return False
            return True
        cur = _reread_task_row(db, {"task_id": _subj,
                                    "correlation_id": _corr})
        if cur is None:
            return False
        conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT from_state, ts FROM transitions WHERE task_id=? "
                "ORDER BY id DESC LIMIT 2", (_subj,)).fetchall()
        finally:
            conn.close()
        if not rows or not rows[0][0]:
            return False
        _before: dict = {"state": rows[0][0]}
        if len(rows) > 1:
            try:
                if float(rows[1][1]) > 0:  # type: ignore[arg-type]
                    _before["updated_at"] = rows[1][1]
            except (TypeError, ValueError):
                pass
        got = _task_receipt_with_digests(cur, None, db, _before)
        if got is None:
            return False
        exp, _detail, digests = got
        return receipt_id == exp and _task_land_receipt_ok(
            receipt_id, digests, _corr, node_id)
    except Exception:
        return False


def local_episode_ok(node_id: str, ev_type: str, ref: str = "") -> bool:
    """F-1: the committed local row must be in the episode this kernel
    event claims — checked by the bridge (continuum_local_check.py) for
    direct step invocations, and reusable by direct callers. LAND reuses
    _drive_land_bound; GATE_APPROVE/RESUME require a resolving approval
    ref present in the committed row and the local gating stage exited;
    REPROPOSE/ACTIVATE require the local re-entry target stage (and a
    resolving, row-present ref when one is carried). Fail closed."""
    _g, _, _seg = str(node_id).partition("/")
    _desan = lambda s: re.sub(r"-([0-9a-f]{4})-", lambda m: chr(int(m.group(1), 16)), s or "")
    _is_phase = _g.startswith("swarm-phases-")
    _is_task = _g.startswith("swarm-tasks-")
    if not (_is_phase or _is_task):
        return True
    _corr_san = _g[len("swarm-phases-"):] if _is_phase else _g[len("swarm-tasks-"):]
    _corr, _subj = _desan(_corr_san), _desan(re.sub(r"^(phase|task)-", "", _seg))
    _rid = ref[len("ledger://receipts/"):] if ref.startswith("ledger://receipts/") else ""
    try:
        if ev_type == "LAND":
            return bool(_rid) and _drive_land_bound(node_id, _rid)
        db = _trusted_land_db()
        if _is_phase:
            cur = _reread_phase_row(db, {"phase_id": _subj, "correlation_id": _corr})
            if cur is None:
                return False
            stage = cur.get("stage", "")
            present = ref in _raw_values([_evidence_of(cur), cur]) if ref else False
            if ev_type == "GATE_APPROVE":
                return bool(ref and present and stage != "human_needed"
                            and _receipt_resolves(ref, _corr, _subj, node_id))
            if ev_type == "RESUME":
                return bool(ref and present and stage not in HOLD_STAGES
                            and stage not in ("gaps_found", "failed", "held", "done-hold", "paused_user_choice")
                            and _receipt_resolves(ref, _corr, _subj, node_id))
            if ev_type in ("REPROPOSE", "ACTIVATE"):
                if stage not in ("verification", "executing", "discussing", "discussed", "planning", "planned"):
                    return False
                return (not ref) or (present and _receipt_resolves(ref, _corr, _subj, node_id))
            return False
        cur = _reread_task_row(db, {"task_id": _subj, "correlation_id": _corr})
        if cur is None:
            return False
        state = cur.get("state", "")
        present = ref in _raw_values([cur.get("notes_json") or {}, cur]) if ref else False
        if ev_type == "GATE_APPROVE":
            return bool(ref and present and state != "ESCALATED"
                        and _receipt_resolves(ref, _corr, _subj, node_id))
        if ev_type == "RESUME":
            return bool(ref and present and state not in ("BLOCKED", "CHANGES_REQUESTED", "FAILED", "RETRY", "CANCELLED", "ESCALATED")
                        and _receipt_resolves(ref, _corr, _subj, node_id))
        if ev_type in ("REPROPOSE", "ACTIVATE"):
            if state not in ("IN_PROGRESS", "CLAIMED", "IN_REVIEW", "VALIDATED", "PLANNED"):
                return False
            return (not ref) or (present and _receipt_resolves(ref, _corr, _subj, node_id))
        return False
    except Exception:
        return False


def drive_event(node_id: str, title: str, owner: str,
                event_dict: dict) -> dict:
    """Drive one raw kernel event on a node (scenario / operator use).

    Refusals are returned as {"refused": True, "why": ...} (the bridge
    result reshaped), never raised and never mirrored.
    """
    if not _mirroring_enabled():
        return {"mirrored": False, "disabled": True}
    # F-2: a direct drive_event caller gets no free GATE_APPROVE/RESUME/LAND:
    # those events must carry a pre-existing external receipt ref, which
    # the bridge additionally resolves (correlation/subject/episode/single-use)
    # before touching the actor. The generic bridge token alone never suffices.
    _t = event_dict.get("type") if isinstance(event_dict, dict) else None
    # F-1: not shape-only -- resolve bound to THIS node's subject/correlation
    # (the bridge additionally enforces subject/digest binding on step).
    def _node_corr_subject() -> tuple[str, str]:
        _g, _, _seg = str(node_id).partition("/")
        _corr_san = _g[len("swarm-phases-"):] if _g.startswith("swarm-phases-") \
            else _g[len("swarm-tasks-"):] if _g.startswith("swarm-tasks-") else ""
        _desan = lambda s: re.sub(r"-([0-9a-f]{4})-",
                                  lambda m: chr(int(m.group(1), 16)), s or "")
        _subj_san = re.sub(r"^(phase|task)-", "", _seg)
        return _desan(_corr_san), _desan(_subj_san)
    if _t in ("GATE_APPROVE", "RESUME"):
        _c, _s = _node_corr_subject()
        if not _receipt_resolves(str(event_dict.get("approvalRef") or ""), _c, _s, node_id):
            return {"refused": True,
                    "why": f"{_t} refused: approvalRef ledger receipt required"}
    if _t == "LAND":
        _ref = str(event_dict.get("evidenceRef") or "")
        _rid = _ref[len("ledger://receipts/"):] if _ref.startswith("ledger://receipts/") else ""
        if not _rid or not _drive_land_bound(node_id, _rid):
            return {"refused": True, "why": "LAND refused: evidenceRef ledger receipt required"}
    if _t == "REPROPOSE":
        _st = node_state(node_id)
        _origin = _st.get("hold_origin") if isinstance(_st, dict) else None
        _gated_hold = _origin == "gated" or (
            _st.get("exists") and _st.get("state") == "held" and _origin in ("", None))
        if _gated_hold and not _valid_approval_marker(event_dict.get("approvalRef")):
            return {"refused": True,
                    "why": "REPROPOSE refused: approvalRef ledger receipt required (gated hold)"}
    if _t == "ACTIVATE":
        _st = node_state(node_id)
        if isinstance(_st, dict) and _st.get("gated_unapproved_repropose") \
                and not _valid_approval_marker(event_dict.get("approvalRef")):
            return {"refused": True,
                    "why": "ACTIVATE refused: approvalRef ledger receipt required (gated hold)"}
    try:
        result = _bridge_step(node_id, title or node_id, owner, event_dict)
    except Exception as exc:  # never-raise: node missing/timeout/OSError/JSON (F-6)
        return {"mirrored": False, "error": str(exc)}
    if result.get("refused"):
        return {"refused": True, "why": result.get("why", "")}
    return result


# --- outbox -------------------------------------------------------------------

def _outbox_lock(path: Path):
    """Exclusive advisory lock serialising append vs flush rewrite (F-7)."""
    import contextlib
    try:
        import fcntl
    except ImportError:  # non-POSIX: lock is a no-op, atomic replace still applies
        return contextlib.nullcontext()
    lock_path = path.with_suffix(".lock")

    class _Lock:
        def __enter__(self):
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = lock_path.open("a+", encoding="utf-8")
            fcntl.flock(self._fh, fcntl.LOCK_EX)
            return self

        def __exit__(self, *a):
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
    return _Lock()


def _append_outbox(entry: dict, outbox_dir: Path | None) -> bool:
    try:
        path = _outbox_path(outbox_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _outbox_lock(path), path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**entry, "queued_at": _now()}) + "\n")
        return True
    except OSError:
        return False


def _outboxed(entry: dict, exc: Exception,
              outbox_dir: Path | None) -> dict:
    queued = _append_outbox(entry, outbox_dir)
    return {"mirrored": False, "outboxed": queued, "error": str(exc)}


def flush_outbox(outbox_dir: Path | None = None) -> dict:
    """Replay queued mirrors in order; keep the ones that still fail.

    Malformed lines never abort the flush (kept verbatim in remaining,
    later entries still replay). A refusal flagged retryable (LAND
    missing evidence, gate/resume missing approval) is retained for a
    later replay once evidence exists; other refusals/noops are done.
    Lines appended during replay are preserved, not overwritten.
    """
    path = _outbox_path(outbox_dir)
    if not path.exists():
        return {"replayed": 0, "remaining": 0}
    initial_lines = path.read_text(encoding="utf-8").splitlines()
    remaining_objs: list[dict] = []
    remaining_raw: list[str] = []
    replayed = 0
    for line in initial_lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            remaining_raw.append(line)
            continue
        if not isinstance(entry, dict):
            remaining_raw.append(line)
            continue
        try:
            result = _replay(entry, outbox_dir)
        except Exception as exc:  # one bad entry never strands the rest
            result = {"mirrored": False, "error": str(exc)}
        if result.get("mirrored") or result.get("noop") \
                or result.get("done"):
            replayed += 1
        elif result.get("refused") and not result.get("retryable"):
            replayed += 1
        else:
            remaining_objs.append(entry)
    # Atomic rewrite under the outbox lock (F-7): appends during replay are
    # re-read inside the lock (never counted by prefix position), and the
    # replacement is a temp file + os.replace, so a crash cannot truncate.
    with _outbox_lock(path):
        try:
            current_lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            current_lines = list(initial_lines)
        # F-7: multiset (Counter) diff, duplicate-aware: a line appended
        # during replay that duplicates an existing line is preserved as
        # an extra copy, never consumed as the known occurrence.
        from collections import Counter
        known = Counter(initial_lines)
        appended = []
        for line in current_lines:
            if known[line] > 0:
                known[line] -= 1
            else:
                appended.append(line)
        out_lines = [json.dumps(e) for e in remaining_objs] \
            + remaining_raw + appended
        if out_lines:
            fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                       prefix=".continuum-outbox-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("".join(l + "\n" for l in out_lines))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        else:
            path.unlink(missing_ok=True)
    return {"replayed": replayed, "remaining": len(out_lines)}


def _reread_phase_row(store_path: Any, queued_to_row: dict, *, require_full: bool = False) -> dict | None:
    """Committed phase_state row for a queued entry, read-only.

    Replay never trusts queued JSONL: the row must exist, match the
    queued phase/correlation, and still be at the queued stage.
    """
    try:
        if not store_path:
            return None
        db = Path(store_path)
        if not db.exists():
            return None
        from .phase_state_store import PhaseStateStore
        conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            r = conn.execute(
                "SELECT * FROM phase_state WHERE phase_id=?",
                (queued_to_row.get("phase_id") or "",)).fetchone()
        finally:
            conn.close()
        if r is None:
            return None
        cur = PhaseStateStore._row_to_dict(r)
        # F-3 (replay): a queued entry omitting evidence/holds/debt/etc.
        # can never borrow the current row's episode fields.
        if require_full and any(k not in queued_to_row for k in
                                ("phase_id", "correlation_id", "stage", "verdict",
                                 "holds", "awaiting", "debt", "evidence")):
            return None
        q_corr = queued_to_row.get("correlation_id")
        if q_corr and cur.get("correlation_id") != q_corr:
            return None
        # F-6: a backlog entry may be behind the current row (later
        # transitions already committed); _replay then mirrors the
        # queued episode. Only when current IS the queued episode must
        # queued fields equal the committed row (F-4).
        # F-3: field equality is unconditional — a queued backlog entry
        # whose payload differs from the committed row in any carried
        # field is fabricated/stale and never trusted, whatever its stage.
        if not queued_to_row.get("stage") or cur.get("stage") == queued_to_row.get("stage"):
            for _k in ("verdict", "holds", "awaiting", "debt", "evidence"):
                if _k in queued_to_row and queued_to_row.get(_k) != cur.get(_k):
                    return None
        return cur
    except Exception:
        return None


def _reread_task_row(store_path: Any, queued_after: dict, *, require_full: bool = False) -> dict | None:
    """Committed task row for a queued entry, read-only (see phase)."""
    try:
        if not store_path:
            return None
        db = Path(store_path)
        if not db.exists():
            return None
        from .taskstore import TaskStore
        store = TaskStore(db, read_only=True)
        try:
            cur = store.get(queued_after.get("task_id") or "")
        finally:
            store.conn.close()
        # F-3 (replay): omission of notes_json/attempt/etc. fails closed.
        if require_full and any(k not in queued_after for k in
                                ("task_id", "correlation_id", "state", "attempt",
                                 "rework_loops", "notes_json", "created_at", "updated_at")):
            return None
        q_corr = queued_after.get("correlation_id")
        if q_corr and cur.get("correlation_id") != q_corr:
            return None
        # F-6: see phase re-read; field equality only for the queued episode.
        # F-3: see phase re-read — unconditional field equality.
        if not queued_after.get("state") or cur.get("state") == queued_after.get("state"):
            for _k in ("attempt", "rework_loops", "notes_json", "created_at", "updated_at"):
                if _k in queued_after and queued_after.get(_k) != cur.get(_k):
                    return None
        return cur
    except Exception:
        return None


def _canonical_store(outbox_dir: Path | None = None) -> Path:
    """Canonical fallback store for replay: tasks.db beside the outbox."""
    return _outbox_path(outbox_dir).parent / "tasks.db"


def _replay_store_candidates(entry: dict,
                             outbox_dir: Path | None = None) -> list[Path]:
    """Trusted stores to re-read on replay (F-2).

    A queued entry's store_path is NEVER honoured on its own word, and
    no DB beside a non-swarm-dir outbox home is trusted: a forged JSONL
    entry plus a planted tasks.db there would self-consistently pass
    verification and drive receipt-free kernel events. Replay verifies
    only against operator-configured stores:
    $SWARM_CONTINUUM_TRUSTED_STORE when set, else the configured swarm
    dir's tasks.db ($SWARM_DIR / paths.swarm_dir()). A queued
    store_path counts only if it resolves to the trusted candidate.
    In the default layout outbox_dir == swarm dir, so the configured
    swarm dir's tasks.db IS the canonical store beside the outbox and
    must be trusted; only candidates inside a NON-swarm-dir outbox
    home (a dir an attacker can write, not operator-configured as the
    swarm dir) are dropped.
    """
    env_store = os.environ.get("SWARM_CONTINUUM_TRUSTED_STORE") or ""
    swarm_db = _swarm_dir() / "tasks.db"
    # Operator-configured trusted store wins over the swarm-dir DB.
    if env_store:
        raw = [Path(env_store).expanduser()]
    else:
        raw = [swarm_db]
    ob = Path(outbox_dir) if outbox_dir else _swarm_dir()
    try:
        ob_res = ob.resolve()
        swarm_res = _swarm_dir().resolve()
    except Exception:
        return raw
    out: list[Path] = []
    for cand in raw:
        try:
            cr = cand.resolve()
        except Exception:
            cr = cand
        inside_ob = cr == ob_res or ob_res in cr.parents
        # Drop a candidate planted inside a non-swarm-dir outbox home;
        # the configured swarm dir itself (and an explicitly configured
        # trusted store) is operator-chosen, even when it coincides
        # with the outbox home in the default layout. The queued
        # store_path is never a candidate on its own, so a DB beside a
        # writable non-swarm outbox can never enter `raw` here.
        if inside_ob and not env_store and ob_res != swarm_res \
                and cr != swarm_res / "tasks.db":
            continue
        if cr not in out:
            out.append(cr)
    return out


def _task_transition_occurred(store_path: Any, before: dict, after: dict) -> bool:
    """F-4: the queued before->after must be the task's latest logged
    transition in the canonical store's transitions table."""
    try:
        db = Path(store_path)
        if not db.exists():
            return False
        conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
        try:
            # F-6: any logged occurrence, not only the latest, so a
            # queued backlog of several transitions can replay in order.
            # F-3: correlation-bound via the tasks row (transitions has no
            # correlation column): the queued correlation must be the
            # committed task's correlation.
            _corr = after.get("correlation_id") or before.get("correlation_id")
            _trow = conn.execute("SELECT correlation_id FROM tasks WHERE task_id=?",
                                 (after.get("task_id") or "",)).fetchone()
            if _corr and _trow and _trow[0] != _corr:
                return False
            row = conn.execute(
                "SELECT ts FROM transitions WHERE task_id=? AND from_state=? AND to_state=? LIMIT 1",
                (after.get("task_id") or "", before.get("state"), after.get("state"))).fetchone()
            # F-3: bind to THIS episode — the logged transition's ts must
            # fall between the queued before/after updated_at stamps, not
            # merely share from->to states from some earlier episode.
            if row:
                try:
                    _ts, _b, _a = float(row[0]), float(before.get("updated_at")), float(after.get("updated_at"))
                except (TypeError, ValueError):
                    return False
                if not (_b - 1 <= _ts <= _a + 1):
                    return False
        finally:
            conn.close()
        return bool(row)
    except Exception:
        return False


def _phase_transition_occurred(store_path: Any, from_row: dict, to_row: dict) -> bool:
    """F-4: queued from->to must match the latest phase_transitions
    history row when present; otherwise fall back to a legal pair."""
    try:
        db = Path(store_path)
        if db.exists():
            conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
            try:
                has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phase_transitions'").fetchone()
                if has:
                    # F-6: any logged occurrence, not only the latest.
                    _cols = {r[1] for r in conn.execute("PRAGMA table_info(phase_transitions)")}
                    if "correlation_id" in _cols:
                        row = conn.execute(
                            "SELECT ts FROM phase_transitions WHERE phase_id=? AND from_stage=? AND to_stage=? AND correlation_id=? LIMIT 1",
                            (to_row.get("phase_id") or "", from_row.get("stage"),
                             to_row.get("stage"), to_row.get("correlation_id") or from_row.get("correlation_id") or "")).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT ts FROM phase_transitions WHERE phase_id=? AND from_stage=? AND to_stage=? LIMIT 1",
                            (to_row.get("phase_id") or "", from_row.get("stage"),
                             to_row.get("stage"))).fetchone()
                    # F-3: bind to this episode — logged ts must equal the
                    # queued row's updated_at (transition_phase stamps both
                    # from the same _now()), never any historical occurrence.
                    if row:
                        return not to_row.get("updated_at") or row[0] == to_row.get("updated_at")
            finally:
                conn.close()
    except Exception:
        pass
    return False  # F-5: no matching logged transition = no replay; never any-legal-pair


def _replay(entry: dict, outbox_dir: Path | None = None) -> dict:
    if not isinstance(entry, dict):
        return {"mirrored": False, "refused": True,
                "why": "malformed outbox entry (not an object)"}
    op = entry.get("op")
    # F-5: stale queued entries expire (7d); never replay indefinitely.
    _qa = entry.get("queued_at")
    if isinstance(_qa, str) and _qa:
        try:
            _qt = datetime.strptime(_qa, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - _qt).days >= 7:
                return {"mirrored": False, "refused": True, "why": "outbox entry expired (7d, F-5)"}
        except ValueError:
            pass
    if op == "phase_transition":
        from_row, queued_to = entry.get("from_row"), entry.get("to_row")
        if not isinstance(from_row, dict) or not isinstance(queued_to, dict):
            return {"mirrored": False, "refused": True,
                    "why": "malformed phase outbox entry"}
        store_path = _canonical_store(outbox_dir)
        current = None
        for candidate in _replay_store_candidates(entry, outbox_dir):
            current = _reread_phase_row(candidate, queued_to, require_full=True)
            if current is not None:
                store_path = candidate
                break
        if current is None or not _phase_transition_occurred(store_path, from_row, queued_to):
            return {"mirrored": False, "refused": True,
                    "why": "outbox phase entry does not match committed "
                           "phase_state / logged transition on re-read (F-4)"}
        # F-5: bind replay to the ORIGINALLY QUEUED evidence episode,
        # never fields edited into the re-read row afterwards.
        # F-6: when the committed row is already past this entry (a
        # backlog), mirror the queued episode, not the final state.
        # F-5(outbox): consumed-approval tracking/logs use the replay
        # outbox home, not the default swarm dir.
        # F-3: never mirror queued field payload — backlog target takes
        # only its stage from the queue; every other field is the
        # committed row's (already equality-checked in _reread_phase_row).
        # F-3: backlog target is the QUEUED episode row (full-presence and
        # ts-bound above), never current-row evidence re-labelled.
        target = current if current.get("stage") == queued_to.get("stage") else dict(queued_to)
        ev = target.get("evidence") or {}
        return _mirror_phase(from_row, target,
                             evidence_digest=ev.get("verifier_digest"),
                             ruling_ref=ev.get("ruling_ref"),
                             outbox_dir=outbox_dir, _replay=True,
                             store_path=store_path)
    if op == "task_transition":
        before, queued_after = entry.get("before"), entry.get("after")
        if not isinstance(before, dict) or not isinstance(queued_after, dict):
            return {"mirrored": False, "refused": True,
                    "why": "malformed task outbox entry"}
        store_path = _canonical_store(outbox_dir)
        current = None
        for candidate in _replay_store_candidates(entry, outbox_dir):
            current = _reread_task_row(candidate, queued_after, require_full=True)
            if current is not None:
                store_path = candidate
                break
        if current is None or not _task_transition_occurred(store_path, before, queued_after):
            return {"mirrored": False, "refused": True,
                    "why": "outbox task entry does not match committed "
                           "task row / logged transition on re-read (F-4)"}
        # F-6/F-5(outbox): as for phases above.
        target = current if current.get("state") == queued_after.get("state") else dict(queued_after)  # F-3: queued episode, see phase above
        reason = entry.get("reason", "")
        return _mirror_task(before, target,
                            reason=reason if isinstance(reason, str) else "",
                            store=None, outbox_dir=outbox_dir, _replay=True,
                            store_path=store_path)
    return {"mirrored": False, "error": f"unknown outbox op {op!r}"}


# --- phase mirror ---------------------------------------------------------------

def _phase_receipt(to_row: dict, digest: str) -> tuple[str, str]:
    corr = sanitise(to_row.get("correlation_id") or "")
    phase = sanitise(to_row.get("phase_id") or "")
    receipt_id = f"rcpt-swarm-{corr}-{phase}-{digest[:32]}"
    detail = (f"swarm phase verifier digest {digest} (64-hex); "
              f"phase {to_row.get('phase_id')}; "
              f"correlation {to_row.get('correlation_id')}; "
              f"verdict {to_row.get('stage')}")
    if to_row.get("stage") == "passed_with_recorded_debt":
        # Only reached after _debt_accepted() verified every entry.
        accepted = sorted({str(d.get("accepted_by"))
                           for d in (to_row.get("debt") or [])
                           if isinstance(d, dict)})
        detail += (f"; recorded debt {json.dumps(to_row.get('debt') or [])} "
                   f"accepted_by={','.join(accepted)}")
    return receipt_id, detail


def _ruling_receipt_id(to_row: dict, ruling_ref: str) -> str:
    corr = sanitise(to_row.get("correlation_id") or "")
    phase = sanitise(to_row.get("phase_id") or "")
    short = hashlib.sha256(ruling_ref.encode("utf-8")).hexdigest()[:24]
    return f"rcpt-swarm-{corr}-{phase}-ruling-{short}"


def _mirror_phase(from_row: dict, to_row: dict, *,
                  evidence_digest: str | None = None,
                  ruling_ref: str | None = None,
                  outbox_dir: Path | None = None,
                  _replay: bool = False,
                  store_path: Any = None) -> dict:
    if not _mirroring_enabled():
        return {"mirrored": False, "disabled": True}
    try:
        kernel_state_for(from_row.get("stage", ""))
        kernel_state_for(to_row.get("stage", ""))
    except ValueError as exc:
        return {"mirrored": False, "refused": True, "why": str(exc)}
    node = phase_node_id(to_row.get("correlation_id") or
                         from_row.get("correlation_id") or "",
                         to_row.get("phase_id") or "")
    title = f"swarm phase {to_row.get('phase_id')}"
    driven: list[dict] = []
    try:
        state = node_state(node)
        if not state.get("exists"):
            created = _bridge_create(node, title, OWNER_PHASE)
            driven.append({"create": created})
            state = _state_from_payload(created) or \
                _state_after_step(created, node) or {"state": "proposed"}

        # Holds-list change at an unchanged stage. Replan from the
        # re-read kernel state after each step: the first BLOCK/HOLD
        # moves the node to held, so any remaining precomputed events
        # would be refused; replanning yields [] once held (additions)
        # or after RESUME (clearances), and the mirror succeeds.
        if from_row.get("stage") == to_row.get("stage"):
            for _ in range(6):
                events = holds_change_events(state.get("state", "proposed"),
                                             from_row, to_row)
                if not events:
                    break
                event = events[0]
                _resume_marker = ""
                if event["type"] == "RESUME":
                    _resume_marker = _phase_approval_marker(
                        from_row, to_row, ruling_ref,
                        exclude=_persisted_consumed_approvals(node, outbox_dir))
                    if not _resume_marker:
                        why = ("RESUME refused: no approval/ruling evidence "
                               "in committed row")
                        _adapter_log({"kind": "gate_refusal", "node_id": node,
                                      "why": why}, outbox_dir)
                        return {"mirrored": False, "refused": True,
                                "retryable": True, "why": why,
                                "node_id": node, "driven": driven}
                    event = {**event, "approvalRef": _resume_marker}
                result = _bridge_step(node, title, OWNER_PHASE, event)
                driven.append({"event": event["type"], "result": result})
                if result.get("refused"):
                    # F-3: holds-loop bridge refusals are retryable, as
                    # in the main loop: a holds-clearance RESUME can pass
                    # the adapter's receipt-mode check (GATE_APPROVE OR
                    # RESUME) yet fail step-mode RESUME timing, and a
                    # non-retryable refusal would make flush_outbox drop
                    # the queued mirror while the local transition stands.
                    return {"mirrored": False, "refused": True,
                            "retryable": True,
                            "why": result.get("why", ""),
                            "node_id": node, "driven": driven}
                if event.get("approvalRef"):
                    _record_consumed_approval(node, str(event["approvalRef"]), outbox_dir)
                state = _state_after_step(result, node) or state
            if driven and any(d.get("event") for d in driven):
                return {"mirrored": True, "node_id": node, "driven": driven}
            return {"mirrored": False, "noop": True,
                    "why": "no holds-list change to mirror",
                    "node_id": node, "driven": driven}

        # Exit from blocked_hold/conflict_hold carrying a ruling: only a
        # PRE-EXISTING human/external ruling receipt counts (F-3). The
        # adapter never mints a ruling receipt from the caller's token
        # and then cites its own mint as RESUME approval. The genuine
        # ledger ref is recorded in the RESUME transition's note.
        ruling_note = ""
        if from_row.get("stage") in HOLD_STAGES and \
                _valid_ruling_ref(ruling_ref) and \
                str(ruling_ref).strip() not in _raw_values(
                    [_evidence_of(from_row), from_row]) and \
                _resolved_approval_marker(
                    ruling_ref,
                    str(to_row.get("correlation_id") or
                        from_row.get("correlation_id") or ""),
                    str(to_row.get("phase_id") or
                        from_row.get("phase_id") or "")):
            ruling_note = str(ruling_ref).strip()

        consumed_approvals: set[str] = _persisted_consumed_approvals(node, outbox_dir)  # F-3/F-8: one receipt, one gate, across invocations
        for _ in range(6):
            step = next_phase_event(state.get("state", "proposed"),
                                    from_row, to_row)
            if step.get("done"):
                if driven and any(d.get("event") or d.get("land")
                                  for d in driven):
                    return {"mirrored": True, "node_id": node,
                            "driven": driven}
                return {"mirrored": False, "noop": True,
                        "why": step.get("why", ""), "node_id": node,
                        "driven": driven}
            if step.get("land"):
                # F-3: bind ONLY to the committed row's digest; a caller
                # argument alone never manufactures verifier evidence.
                committed = (to_row.get("evidence") or {}).get("verifier_digest")
                digest = committed
                if not _valid_digest(digest):
                    why = ("LAND refused: no valid verifier_digest "
                           "(64-hex) evidence for the passed verdict")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
                if to_row.get("stage") == "passed_with_recorded_debt" \
                        and not _debt_accepted(to_row):
                    why = ("LAND refused: passed_with_recorded_debt debt[] "
                           "missing or not accepted_by='user'")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
                receipt_id, _detail = _phase_receipt(to_row, str(digest))
                # F-3: NO self-seeding. The receipt must already exist,
                # minted by the independent phase verifier, citing this
                # digest and bound to this correlation; we only verify.
                _corr = str(to_row.get("correlation_id") or "")
                land_receipt = _phase_land_receipt(receipt_id, _corr, node)
                if land_receipt is None or str(digest) not in str(land_receipt.get("detail") or ""):
                    why = ("LAND refused: no pre-existing independent "
                           "phase-verifier receipt for verifier_digest")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
                if to_row.get("stage") == "passed_with_recorded_debt":
                    _norm = re.sub(r"[\s\"']", "", str(land_receipt.get("detail") or "")).lower()
                    if "accepted_by=user" not in _norm:
                        why = ("LAND refused: verifier receipt does not cite "
                               "debt accepted_by=user")
                        _adapter_log({"kind": "land_refusal", "node_id": node,
                                      "why": why}, outbox_dir)
                        return {"mirrored": False, "refused": True,
                                "retryable": True, "why": why,
                                "node_id": node, "driven": driven}
                driven.append({"evidence_receipt": receipt_id,
                               "detail": str(land_receipt.get("detail") or "")})
                event = {"type": "LAND",
                         "evidenceRef": f"ledger://receipts/{receipt_id}"}
                result = _bridge_step(node, title, OWNER_PHASE, event)
                driven.append({"event": "LAND", "result": result})
                if result.get("refused"):
                    # F-3: LAND bridge refusals are retryable (evidence
                    # may resolve on a later replay), never dropped.
                    return {"mirrored": False, "refused": True,
                            "retryable": True,
                            "why": result.get("why", ""),
                            "node_id": node, "driven": driven}
                return {"mirrored": True, "node_id": node, "driven": driven}
            event = step["event"]
            approval_marker = ""
            if event["type"] in ("GATE_APPROVE", "RESUME"):
                # F-6: fall through to the next distinct marker once one
                # is consumed instead of re-selecting it and refusing.
                approval_marker = _phase_approval_marker(
                    from_row, to_row, ruling_ref, exclude=consumed_approvals)
                if approval_marker and ruling_note and approval_marker != ruling_note \
                        and ruling_note not in consumed_approvals:
                    approval_marker = ruling_note
                if not approval_marker \
                        or approval_marker in consumed_approvals:
                    why = (f"{event['type']} refused: no unconsumed "
                           f"approval/ruling evidence in committed row")
                    _adapter_log({"kind": "gate_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
            elif event["type"] in ("REPROPOSE", "ACTIVATE"):
                # F-1: rework re-entry from a gated-origin hold needs the
                # resolving approvalRef attached (bridge refused bare
                # REPROPOSE/ACTIVATE there, non-retryably, stranding the
                # node). Attach an unconsumed marker when presented; from
                # a gated hold with none, refuse retryably so replay can
                # succeed once evidence is recorded in the committed row.
                approval_marker = _phase_approval_marker(
                    from_row, to_row, ruling_ref, exclude=consumed_approvals)
                if approval_marker and ruling_note and approval_marker != ruling_note \
                        and ruling_note not in consumed_approvals:
                    approval_marker = ruling_note
                if not approval_marker:
                    _st = node_state(node)
                    if _st.get("hold_origin") == "gated" \
                            or _st.get("gated_unapproved_repropose"):
                        why = (f"{event['type']} refused: no unconsumed "
                               f"approval/ruling evidence for gated-origin "
                               f"rework re-entry")
                        _adapter_log({"kind": "gate_refusal", "node_id": node,
                                      "why": why}, outbox_dir)
                        return {"mirrored": False, "refused": True,
                                "retryable": True, "why": why,
                                "node_id": node, "driven": driven}
            if approval_marker:
                event = {**event, "approvalRef": approval_marker}
            if event["type"] == "RESUME" and ruling_note:
                event = {**event, "note": ruling_note}
            result = _bridge_step(node, title, OWNER_PHASE, event)
            driven.append({"event": event["type"], "result": result})
            if result.get("refused"):
                # F-4/F-1: refusal on approval-bearing/gated-rework event
                # is retryable, never a burned (dropped) entry.
                return {"mirrored": False, "refused": True,
                        **({"retryable": True} if approval_marker
                           or event["type"] in ("REPROPOSE", "ACTIVATE") else {}),
                        "why": result.get("why", ""),
                        "node_id": node, "driven": driven}
            if approval_marker:
                consumed_approvals.add(approval_marker)
                _record_consumed_approval(node, approval_marker, outbox_dir)
                if approval_marker == ruling_note:
                    ruling_note = ""
            state = _state_after_step(result, node) or state
        return {"mirrored": False, "node_id": node, "driven": driven,
                "why": "drive-toward did not converge in 6 steps"}
    except Exception as exc:
        if _replay:
            return {"mirrored": False, "error": str(exc)}
        return _outboxed({"op": "phase_transition", "from_row": from_row,
                          "to_row": to_row,
                          "evidence_digest": evidence_digest,
                          "ruling_ref": ruling_ref,
                          "store_path": str(store_path or (
                              _canonical_store(outbox_dir)))}, exc, outbox_dir)


def mirror_phase_transition(store: Any, from_row: dict, to_row: dict, *,
                            evidence_digest: str | None = None,
                            ruling_ref: str | None = None) -> dict:
    """Mirror one PhaseStateStore transition onto the continuum.

    `store` is the PhaseStateStore (its db directory is the outbox
    home). Never raises.
    """
    try:
        store_path = getattr(store, "path", None) if store is not None else None
        outbox_dir = Path(store_path).parent if store_path else None
        return _mirror_phase(from_row, to_row,
                             evidence_digest=evidence_digest,
                             ruling_ref=ruling_ref, outbox_dir=outbox_dir,
                             store_path=store_path)
    except Exception as exc:  # the hook must never break the transition
        return {"mirrored": False, "error": str(exc)}


# --- task mirror ----------------------------------------------------------------

def _task_verdict_rows(store: Any, task_id: str,
                       store_path: Any = None) -> list[dict]:
    """Signed gate verdict rows for a task (verdicts table).

    Prefers the live store connection, then the store's own db path
    (the same path mirror_task_transition uses for the outbox home),
    then an explicit store_path carried on outbox entries (replay
    passes store=None), and only lastly the default swarm dir. The
    filesystem fallback opens read-only and never creates a db."""
    try:
        if store is not None and getattr(store, "conn", None) is not None:
            rows = store.conn.execute(
                "SELECT * FROM verdicts WHERE task_id=? ORDER BY id",
                (task_id,)).fetchall()
            return [dict(r) for r in rows]
        if store is not None and getattr(store, "path", None) is not None:
            db = Path(store.path)
        elif store_path is not None:
            db = Path(store_path)
        else:
            db = _swarm_dir() / "tasks.db"
        if not db.exists():
            return []
        conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM verdicts WHERE task_id=? ORDER BY id",
                (task_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception:
        return []


def _envelope_digests(rows: list[dict], correlation_id: str = "",
                      since: float | None = None,
                      required_gates: Any = ()) -> list[str]:
    """Digests of VERIFIED signed gate verdicts only (F12).

    An envelope counts only if gates.validate_verdict verifies its
    signature, it names the row's task, its correlation strictly
    matches this task's, it was issued at/after `since` (the row's
    verdicts_since rework cut-off), and its verdict is pass/waive.
    When required_gates is given, every required gate must have such
    a pass/waive at/after the cut-off, else no digest counts -- a
    historical envelope from before a rework can never land a later
    transition. Mere presence of an envelope_json string is not evidence.
    """
    if not correlation_id:
        return []  # F-4: unbound envelopes never count, under any correlation
    digests: list[str] = []
    gates_seen: set[str] = set()
    for row in rows:
        env = row.get("envelope_json")
        if not env:
            continue
        try:
            from .gates import validate_verdict
            parsed = json.loads(env) if isinstance(env, str) else env
            payload = validate_verdict(parsed)
        except Exception:
            continue
        if row.get("task_id") and payload.get("task_id") != row.get("task_id"):
            continue
        env_corr = parsed.get("correlation_id") if isinstance(parsed, dict) else None
        if env_corr != correlation_id:
            continue
        if payload.get("correlation_id") \
                and payload.get("correlation_id") != correlation_id:
            continue
        if payload.get("verdict") not in ("pass", "waive"):
            continue
        if since is not None:
            # F-5/F-6: a present cut-off (including 0/negative) applies;
            # missing/unparseable timestamps never pass it.
            try:
                if float(payload.get("issued_at")) < since:  # type: ignore[arg-type]
                    continue
                if float(row.get("ts")) < since:  # type: ignore[arg-type]
                    continue
            except (TypeError, ValueError):
                continue
        if row.get("sig") and parsed.get("sig") != row.get("sig"):
            continue
        if payload.get("gate"):
            gates_seen.add(str(payload["gate"]))
        digests.append(
            hashlib.sha256(str(env).encode("utf-8")).hexdigest())
    if required_gates and not set(required_gates) <= gates_seen:
        return []
    return digests


def _task_reworked(after: dict, before: dict | None = None) -> bool:
    for src in (after, before or {}):
        if not isinstance(src, dict):
            continue
        for key in ("attempt", "rework_loops"):
            v = src.get(key)
            try:
                if float(v) > 0:  # type: ignore[arg-type]
                    return True
            except (TypeError, ValueError):
                if v not in (None, ""):
                    return True
    return False


def _task_receipt_with_digests(after: dict, store: Any,
                               store_path: Any = None,
                               before: dict | None = None
                               ) -> tuple[str, str, list[str]] | None:
    """(receipt_id, detail) for an APPROVED/DONE landing, or None when
    nothing resolvable exists (the caller records a refusal instead).
    Bound to the current transition: correlation, verdicts_since
    cut-off, required gates, before->after states and attempt, so a
    receipt/envelope minted for an earlier landing cannot be replayed."""
    task_id = after.get("task_id") or ""
    corr = after.get("correlation_id") or ""
    if not corr:
        return None  # F-4: no correlation binding = no LAND evidence
    notes = after.get("notes_json") or {}
    raw_since = notes.get("verdicts_since")
    have_since = raw_since is not None and raw_since != ""
    try:
        since = float(raw_since) if have_since else 0.0  # type: ignore[arg-type]
    except (TypeError, ValueError):
        since = 0.0
        have_since = False
    # F-5: verdicts_since=0/negative is present-but-invalid, not a cut-off
    # that passes everything; treat as no valid cut-off (reworked refuses).
    if have_since and since <= 0:
        have_since = False
        since = 0.0
    if not have_since:
        if _task_reworked(after, before):
            return None  # F-6: no cut-off on a reworked task = no evidence
        # F-4: never pass since=None (all-history). Derive the episode
        # cut-off from the row's own timestamps; with none, fail closed
        # rather than letting a copied historical envelope land this task.
        derived: float | None = None
        for _src, _k in (((before or {}), "updated_at"),
                         ((before or {}), "created_at"),
                         (after, "created_at"), (after, "updated_at")):
            try:
                _v = float(_src.get(_k))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if _v > 0:
                derived = _v
                break
        if derived is None:
            return None
        since = derived
        have_since = True
    required: list[str] = []
    try:
        from .taskstore import _gates_of
        required = list(_gates_of(after))  # type: ignore[arg-type]
    except Exception:
        required = list((notes.get("gates") or []))
    if not required:
        return None  # F-4: no required gates on the row = no LAND evidence
    rows = _task_verdict_rows(store, task_id, store_path)
    digests = _envelope_digests(rows, corr, since, required)
    result = notes.get("result")
    binding = (f"transition {(before or {}).get('state', '')}->"
               f"{after.get('state', '')}; verdicts_since {since}; "
               f"attempt {after.get('attempt')}; "
               f"rework_loops {after.get('rework_loops')}")
    if after.get("state") == "APPROVED":
        if not digests:
            return None
        joined = ",".join(digests)
        short = hashlib.sha256(
            f"{joined};{binding}".encode("utf-8")).hexdigest()[:32]
        detail = (f"signed gate verdict envelopes for task {task_id} "
                  f"(correlation {corr}); {binding}; envelope digests: "
                  f"{', '.join(digests)}")
        return (f"rcpt-swarm-{sanitise(corr)}-{sanitise(task_id)}-{short}",
                detail, list(digests))
    # DONE: verified signed gate verdicts are required (F-4). Hashing a
    # caller-controlled result does not authenticate it, so a result-only
    # row can never LAND; the result digest is cited only alongside them.
    if not digests:
        return None
    parts = [f"verdict envelope digests: {', '.join(digests)}", binding]
    if result:
        result_digest = hashlib.sha256(
            json.dumps(result, sort_keys=True).encode("utf-8")).hexdigest()
        parts.append(f"recorded result digest {result_digest}")
    seed = ";".join(parts)
    short = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    detail = f"task {task_id} (correlation {corr}) completion evidence: {seed}"
    return (f"rcpt-swarm-{sanitise(corr)}-{sanitise(task_id)}-{short}",
            detail, list(digests))


def _task_receipt(after: dict, store: Any,
                  store_path: Any = None,
                  before: dict | None = None) -> tuple[str, str] | None:
    got = _task_receipt_with_digests(after, store, store_path, before)
    return got[:2] if got is not None else None


def _task_land_receipt_ok(receipt_id: str, digests: list[str],
                          correlation: str = "", node: str = "") -> bool:
    """F-1: a PRE-EXISTING independent task-verdict receipt must
    resolve bound to this node (F-2: the bridge's node-scoped check
    still passes a crash-replay consumed only by this node's matching
    last ledger row, and rejects consumption elsewhere), be
    tool/caller swarm-task-gate-verdicts, bind to this correlation,
    and cite the verified digests."""
    if not receipt_id or not digests:
        return False
    try:
        code, payload, _err = _bridge(
            ["receipt", receipt_id, correlation, "", node, "LAND"])
    except Exception:
        return False
    if code != 0 or not isinstance(payload, dict):
        return False
    if payload.get("resolves") is not True:
        return False
    if payload.get("tool") != "swarm-task-gate-verdicts" or payload.get("caller") != "swarm-task-gate-verdicts":
        return False
    if correlation and payload.get("correlation") != correlation:
        return False
    detail = str(payload.get("detail") or "")
    return all(d in detail for d in digests)


def _mirror_task(before: dict, after: dict, *, reason: str = "",
                 store: Any = None, outbox_dir: Path | None = None,
                 _replay: bool = False, store_path: Any = None) -> dict:
    if not _mirroring_enabled():
        return {"mirrored": False, "disabled": True}
    try:
        task_kernel_state_for(before.get("state", ""))
        task_kernel_state_for(after.get("state", ""))
    except ValueError as exc:
        return {"mirrored": False, "refused": True, "why": str(exc)}
    node = task_node_id(after.get("correlation_id") or
                        before.get("correlation_id") or "",
                        after.get("task_id") or "")
    title = f"swarm task {after.get('task_id')}"
    driven: list[dict] = []
    try:
        state = node_state(node)
        if not state.get("exists"):
            created = _bridge_create(node, title, OWNER_TASK)
            driven.append({"create": created})
            state = _state_from_payload(created) or \
                _state_after_step(created, node) or {"state": "proposed"}
        if before.get("state") == after.get("state"):
            return {"mirrored": False, "noop": True,
                    "why": "no state change", "node_id": node,
                    "driven": driven}
        consumed_task_approvals: set[str] = _persisted_consumed_approvals(node, outbox_dir)  # F-3/F-8, as for phases
        for _ in range(6):
            step = next_task_event(state.get("state", "proposed"),
                                   before, after, reason=reason)
            if step.get("done"):
                if driven and any(d.get("event") or d.get("land")
                                  for d in driven):
                    return {"mirrored": True, "node_id": node,
                            "driven": driven}
                return {"mirrored": False, "noop": True,
                        "why": step.get("why", ""), "node_id": node,
                        "driven": driven}
            if step.get("land"):
                receipt = _task_receipt_with_digests(
                    after, store, store_path, before)
                if receipt is None:
                    why = (f"LAND refused for task {after.get('task_id')}: "
                           f"no resolvable verdict/result evidence")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
                receipt_id, detail, digests = receipt
                # F-1: NO self-seeding — receipt must pre-exist, minted
                # by the independent gate-verdict writer.
                if not _task_land_receipt_ok(receipt_id, digests,
                                             str(after.get("correlation_id") or ""), node):
                    why = (f"LAND refused for task {after.get('task_id')}: "
                           f"seeded task-verdict receipt does not resolve "
                           f"with verified envelope digests")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
                event = {"type": "LAND",
                         "evidenceRef": f"ledger://receipts/{receipt_id}"}
                result = _bridge_step(node, title, OWNER_TASK, event)
                driven.append({"event": "LAND", "result": result})
                if result.get("refused"):
                    # F-3: LAND bridge refusals are retryable (evidence
                    # may resolve on a later replay), never dropped.
                    return {"mirrored": False, "refused": True,
                            "retryable": True,
                            "why": result.get("why", ""),
                            "node_id": node, "driven": driven}
                return {"mirrored": True, "node_id": node, "driven": driven}
            event = step["event"]
            task_marker = ""
            if event["type"] in ("GATE_APPROVE", "RESUME"):
                task_marker = _task_approval_marker(
                    before, after, exclude=consumed_task_approvals)
                if not task_marker \
                        or task_marker in consumed_task_approvals:
                    why = (f"{event['type']} refused: no unconsumed "
                           f"approval/ruling evidence in committed task row")
                    _adapter_log({"kind": "gate_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True,
                            "retryable": True, "why": why,
                            "node_id": node, "driven": driven}
            elif event["type"] in ("REPROPOSE", "ACTIVATE"):
                # F-1: as for phases — attach the resolving approval for
                # gated-origin rework, else retryable refusal (never a
                # bare bridge refusal the outbox flush would drop).
                task_marker = _task_approval_marker(
                    before, after, exclude=consumed_task_approvals)
                if not task_marker:
                    _st = node_state(node)
                    if _st.get("hold_origin") == "gated" \
                            or _st.get("gated_unapproved_repropose"):
                        why = (f"{event['type']} refused: no unconsumed "
                               f"approval/ruling evidence for gated-origin "
                               f"rework re-entry")
                        _adapter_log({"kind": "gate_refusal", "node_id": node,
                                      "why": why}, outbox_dir)
                        return {"mirrored": False, "refused": True,
                                "retryable": True, "why": why,
                                "node_id": node, "driven": driven}
            if task_marker:
                event = {**event, "approvalRef": task_marker}
            result = _bridge_step(node, title, OWNER_TASK, event)
            if task_marker and not result.get("refused"):
                consumed_task_approvals.add(task_marker)
                _record_consumed_approval(node, task_marker, outbox_dir)
            driven.append({"event": event["type"], "result": result})
            if result.get("refused"):
                return {"mirrored": False, "refused": True,
                        **({"retryable": True} if task_marker
                           or event["type"] in ("REPROPOSE", "ACTIVATE") else {}),
                        "why": result.get("why", ""),
                        "node_id": node, "driven": driven}
            state = _state_after_step(result, node) or state
        return {"mirrored": False, "node_id": node, "driven": driven,
                "why": "drive-toward did not converge in 6 steps"}
    except Exception as exc:
        if _replay:
            return {"mirrored": False, "error": str(exc)}
        return _outboxed({"op": "task_transition", "before": before,
                          "after": after, "reason": reason,
                          "store_path": str(store_path or (
                              store.path if store is not None
                              and getattr(store, "path", None) is not None
                              else ""))}, exc, outbox_dir)


def mirror_task_transition(task_row_before: dict, task_row_after: dict, *,
                           reason: str = "", store: Any = None) -> dict:
    """Mirror one TaskStore.transition (post-commit) onto the continuum.

    Never raises. `store` (the TaskStore) is used for the verdicts
    query behind APPROVED/DONE receipts and for the outbox home.
    """
    outbox_dir = None
    if store is not None and getattr(store, "path", None) is not None:
        outbox_dir = Path(store.path).parent
    try:
        return _mirror_task(task_row_before, task_row_after, reason=reason,
                            store=store, outbox_dir=outbox_dir)
    except Exception as exc:  # the hook must never break the transition
        return {"mirrored": False, "error": str(exc)}
