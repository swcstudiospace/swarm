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
xstate package installed (package.json optionalDependencies), bendsql and
a python with nats-py on the host.

Standard library only.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from .continuum import kernel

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
    """Node ids carry no dots, whitespace or "/" (flow taxonomy). Every other character outside [A-Za-z0-9_-] is
    written as "~" and its hex, so distinct identifiers never share a node and none can shift the graph/node split."""
    return re.sub(r"[^A-Za-z0-9_-]", lambda m: "~" + m.group().encode("utf-8").hex(), str(part))


def phase_node_id(correlation_id: str, phase_id: str) -> str:
    return (f"swarm-phases-{sanitise(correlation_id)}"
            f"/phase-{sanitise(phase_id)}")


def task_node_id(correlation_id: str, task_id: str) -> str:
    return (f"swarm-tasks-{sanitise(correlation_id)}"
            f"/task-{sanitise(task_id)}")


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

def _gate_question(row: dict[str, Any] | None) -> str:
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


def next_phase_event(kernel_state: str, from_row: dict[str, Any], to_row: dict[str, Any]) -> dict[str, Any]:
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
                              "note": f"local transition {from_stage} -> {to_stage}"}}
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
            if K != "gated":
                return {"done": True, "why": "re-entry complete"}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "gated":
            return {"event": {"type": "GATE_APPROVE",
                              "note": f"local transition {from_stage} -> {to_stage}"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"done": True,
                "why": f"intra-active move {from_stage} -> {to_stage} "
                       f"(documented no-op at kernel granularity)"}

    # target == proposed: arriving at a fresh phase / not_run — creation
    # is the whole mirror, no kernel event exists for it.
    return {"done": True, "why": "proposed is creation, not an event"}


def next_task_event(kernel_state: str, before: dict[str, Any], after: dict[str, Any],
                    *, reason: str = "") -> dict[str, Any]:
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
                              "note": f"local transition {from_state} -> {to_state}"}}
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
            if K != "gated":
                return {"done": True, "why": "re-entry complete"}
        if K == "proposed":
            return {"event": {"type": "ACTIVATE"}}
        if K == "gated":
            return {"event": {"type": "GATE_APPROVE",
                              "note": f"local transition {from_state} -> {to_state}"}}
        if K == "held":
            return {"event": {"type": "RESUME"}}
        return {"done": True,
                "why": f"intra-active move {from_state} -> {to_state} "
                       f"(documented no-op at kernel granularity)"}

    return {"done": True, "why": "proposed is creation, not an event"}


def holds_change_events(kernel_state: str, from_row: dict[str, Any],
                        to_row: dict[str, Any]) -> list[dict[str, Any]]:
    """Kernel events for a holds-list change at an unchanged stage.

    New blocked_hold/conflict_hold kind -> BLOCK; any other new hold
    kind -> HOLD; all holds cleared while the node is held -> RESUME.
    Returns a list of event dicts (possibly empty). Pure.
    """
    def kinds(row: dict[str, Any]) -> set[str]:
        return {kind for hold in row.get("holds") or []
                if (kind := hold.get("kind") if isinstance(hold, dict) else str(hold))}

    before_kinds, after_kinds = kinds(from_row), kinds(to_row)
    new_kinds = after_kinds - before_kinds
    events: list[dict[str, Any]] = []
    if kernel_state in ("active", "gated"):
        events.extend({"type": "BLOCK", "reason": f"hold added: {kind}"}
                      for kind in sorted(new_kinds & set(BLOCK_HOLD_KINDS)))
        events.extend({"type": "HOLD", "reason": f"hold added: {kind}"}
                      for kind in sorted(new_kinds - set(BLOCK_HOLD_KINDS)))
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


def _outbox_path(outbox_dir: Path | None = None) -> Path:
    return (outbox_dir or _swarm_dir()) / "continuum-outbox.jsonl"


def _outbox_key() -> bytes:
    """Keyed on the plane password: only a process that may write the ledger can queue a replay for it."""
    path = Path(os.environ.get("CONTINUUM_PASS_FILE") or Path.home() / ".continuum/databend-omega.pass")
    return hashlib.sha256(b"swarm-continuum-outbox\0" + path.read_bytes().strip()).digest()


def _outbox_mac(entry: dict[str, Any], key: bytes) -> str:
    body = json.dumps({k: v for k, v in entry.items() if k != "mac"}, sort_keys=True, separators=(",", ":"))
    return hmac.new(key, body.encode("utf-8"), hashlib.sha256).hexdigest()


def _adapter_log(entry: dict[str, Any], outbox_dir: Path | None = None) -> None:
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


def _bridge(args: list[str], timeout: int = 60) -> tuple[int, dict[str, Any], str]:
    proc = subprocess.run(
        ["node", str(BRIDGE), *args],
        capture_output=True, text=True, timeout=timeout)
    out = proc.stdout.strip()
    try:
        payload = json.loads(out) if out else {}
    except ValueError:
        payload = {"raw": out}
    return proc.returncode, payload, proc.stderr.strip()


def _bridge_create(node_id: str, title: str, owner: str) -> dict[str, Any]:
    code, payload, err = _bridge(["create", node_id, title, owner])
    if code != 0:
        raise BridgeError(f"bridge create failed ({code}): {err or payload}")
    return payload


def _bridge_step(node_id: str, title: str, owner: str, event: dict[str, Any]) -> dict[str, Any]:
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
                 correlation: str = "") -> dict[str, Any]:
    code, payload, err = _bridge(
        ["seed-receipt", receipt_id, tool, outcome, detail, correlation])
    if code != 0:
        raise BridgeError(
            f"bridge seed-receipt failed ({code}): {err or payload}")
    return payload


def node_state(node_id: str) -> dict[str, Any]:
    """Current snapshot summary. {"exists": False} when unknown, with "unreachable": True and the error when the
    plane could not be asked (never raises)."""
    try:
        code, payload, err = _bridge(["state", node_id])
    except Exception as exc:
        return {"exists": False, "unreachable": True, "error": str(exc), "node_id": node_id}
    if code != 0:
        return {"exists": False, "unreachable": True, "error": err or str(payload), "node_id": node_id}
    return payload


def _read_state(node_id: str) -> dict[str, Any]:
    """node_state for the mirror loops: an unreachable plane is a failure to retry, not a missing node."""
    state = node_state(node_id)
    if state.get("unreachable"):
        raise BridgeError(f"bridge state failed for {node_id}: {state.get('error')}")
    return state


def board(prefix: str) -> list[dict[str, Any]]:
    code, payload, err = _bridge(["board", prefix])
    if code != 0:
        raise BridgeError(f"bridge board failed ({code}): {err or payload}")
    results: list[dict[str, Any]] = payload.get("results", [])
    return results


def drive_event(node_id: str, title: str, owner: str,
                event_dict: dict[str, Any]) -> dict[str, Any]:
    """Drive one raw kernel event on a node (scenario / operator use).

    Refusals are returned as {"refused": True, "why": ...} (the bridge
    result reshaped), never raised and never mirrored.
    """
    if not _mirroring_enabled():
        return {"mirrored": False, "disabled": True}
    try:
        result = _bridge_step(node_id, title or node_id, owner, event_dict)
    except BridgeError as exc:
        return {"mirrored": False, "error": str(exc)}
    if result.get("refused"):
        return {"refused": True, "why": result.get("why", "")}
    return result


# --- outbox -------------------------------------------------------------------

@contextlib.contextmanager
def _locked(path: Path, *, wait: bool = True) -> Iterator[bool]:
    """Hold an advisory lock on `<path>`; with wait=False, yields False when another process holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _append_outbox(entry: dict[str, Any], outbox_dir: Path | None) -> bool:
    try:
        path = _outbox_path(outbox_dir)
        entry = {**entry, "queued_at": _now()}
        entry["mac"] = _outbox_mac(entry, _outbox_key())
        with _locked(path.with_name(path.name + ".lock")), path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        return True
    except OSError:
        return False


def _entry_node(entry: dict[str, Any]) -> tuple[str, str, str]:
    """The node an entry drives: entries of one node replay in order."""
    row = entry.get("after") or entry.get("to_row") or {}
    return (str(entry.get("op")), str(row.get("correlation_id") or ""), str(row.get("task_id") or row.get("phase_id") or ""))


def _outboxed(entry: dict[str, Any], exc: Exception,
              outbox_dir: Path | None) -> dict[str, Any]:
    queued = _append_outbox(entry, outbox_dir)
    return {"mirrored": False, "outboxed": queued, "error": str(exc)}


def flush_outbox(outbox_dir: Path | None = None) -> dict[str, Any]:
    """Replay queued mirrors in order; keep the ones that still fail.

    A replay the machine refuses counts as replayed: the refusal means
    the node's history already carries the transition (or can never
    carry it), so the entry has done its work. Once a node's entry has to
    stay, its later ones stay behind it. An entry this adapter did not
    sign is never replayed; it is set aside in
    continuum-outbox.rejected.jsonl. One flush runs at a time, and
    mirrors may keep queueing while it does.
    """
    path = _outbox_path(outbox_dir)
    with _locked(path.with_name(path.name + ".flush.lock"), wait=False) as alone:
        if not alone:
            return {"replayed": 0, "remaining": 0, "rejected": 0, "busy": True}
        return _flush(path)


def _flush(path: Path) -> dict[str, Any]:
    queue_lock = path.with_name(path.name + ".lock")
    # Take the queue: mirrors append to a fresh file meanwhile. A flush that died leaves its take, replayed first.
    taken = path.with_name(path.name + ".taken")
    with _locked(queue_lock):
        if path.exists():
            with taken.open("a", encoding="utf-8") as handle:
                handle.write(path.read_text(encoding="utf-8"))
            path.unlink()
    if not taken.exists():
        return {"replayed": 0, "remaining": 0, "rejected": 0}
    lines = [line for line in taken.read_text(encoding="utf-8").splitlines() if line.strip()]
    try:
        key = _outbox_key()
    except OSError as exc:
        return {"replayed": 0, "remaining": len(lines), "rejected": 0, "error": str(exc)}
    remaining: list[str] = []
    rejected: list[str] = []
    blocked: set[tuple[str, str, str]] = set()

    def settle(line: str) -> None:
        """Replay one queued line, filing it under `rejected` or `remaining` unless it is spent."""
        try:
            entry = json.loads(line)
            signed = isinstance(entry, dict) and hmac.compare_digest(str(entry.get("mac", "")), _outbox_mac(entry, key))
        except ValueError:
            signed = False
        if not signed:
            rejected.append(line)
            return
        node = _entry_node(entry)
        if node in blocked:
            remaining.append(line)
            return
        result = _replay(entry, path.parent)
        if not (result.get("mirrored") or result.get("refused")
                or result.get("noop") or result.get("done")):
            remaining.append(line)
            blocked.add(node)

    kernel.each(settle, lines)
    replayed = len(lines) - len(remaining) - len(rejected)
    if rejected:
        with path.with_name("continuum-outbox.rejected.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in rejected))
    with _locked(queue_lock):
        newer = path.read_text(encoding="utf-8") if path.exists() else ""
        if remaining or newer:
            path.write_text("".join(line + "\n" for line in remaining) + newer, encoding="utf-8")
        taken.unlink(missing_ok=True)
    return {"replayed": replayed, "remaining": len(remaining), "rejected": len(rejected)}


def _replay(entry: dict[str, Any], outbox_dir: Path) -> dict[str, Any]:
    op = entry.get("op")
    if op == "phase_transition":
        return _mirror_phase(entry["from_row"], entry["to_row"],
                             evidence_digest=entry.get("evidence_digest"),
                             ruling_ref=entry.get("ruling_ref"),
                             outbox_dir=outbox_dir, _replay=True)
    if op == "task_transition":
        from .taskstore import TaskStore

        db = entry.get("db")
        if not db or not Path(db).is_file():
            return {"mirrored": False, "error": f"task store {db!r} is not there"}
        # The original store: its verdicts are the evidence for a landing.
        with TaskStore(db, read_only=True) as store:
            return _mirror_task(entry["before"], entry["after"],
                                reason=entry.get("reason", ""), store=store,
                                outbox_dir=outbox_dir, _replay=True)
    return {"mirrored": False, "error": f"unknown outbox op {op!r}"}


# --- phase mirror ---------------------------------------------------------------

def _phase_receipt(to_row: dict[str, Any], digest: str) -> tuple[str, str]:
    corr = sanitise(to_row.get("correlation_id") or "")
    phase = sanitise(to_row.get("phase_id") or "")
    receipt_id = f"rcpt-swarm-{corr}-{phase}-{digest[:16]}"
    detail = (f"swarm phase verifier digest {digest} (64-hex); "
              f"phase {to_row.get('phase_id')}; "
              f"correlation {to_row.get('correlation_id')}; "
              f"verdict {to_row.get('stage')}")
    if to_row.get("stage") == "passed_with_recorded_debt":
        detail += (f"; recorded debt {json.dumps(to_row.get('debt') or [])} "
                   f"with accepted_by='user'")
    return receipt_id, detail


def _ruling_receipt_id(to_row: dict[str, Any], ruling_ref: str) -> str:
    corr = sanitise(to_row.get("correlation_id") or "")
    phase = sanitise(to_row.get("phase_id") or "")
    short = hashlib.sha256(ruling_ref.encode("utf-8")).hexdigest()[:12]
    return f"rcpt-swarm-{corr}-{phase}-ruling-{short}"


def _mirror_phase(from_row: dict[str, Any], to_row: dict[str, Any], *,
                  evidence_digest: str | None = None,
                  ruling_ref: str | None = None,
                  outbox_dir: Path | None = None,
                  _replay: bool = False) -> dict[str, Any]:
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
    driven: list[dict[str, Any]] = []
    try:
        state = _read_state(node)
        if not state.get("exists"):
            created = _bridge_create(node, title, OWNER_PHASE)
            driven.append({"create": created})
            state = {"state": "proposed"}

        # Holds-list change at an unchanged stage: single-shot events.
        if from_row.get("stage") == to_row.get("stage"):
            def mirror_hold_event(event: dict[str, Any]) -> dict[str, Any] | None:
                result = _bridge_step(node, title, OWNER_PHASE, event)
                driven.append({"event": event["type"], "result": result})
                if result.get("refused"):
                    return {"mirrored": False, "refused": True,
                            "why": result.get("why", ""),
                            "node_id": node, "driven": driven}
                _read_state(node)  # an unreadable node queues the transition for replay
                return None

            refusal = kernel.first(mirror_hold_event, holds_change_events(
                state.get("state", "proposed"), from_row, to_row))
            if refusal is not None:
                return refusal
            if driven and any(d.get("event") for d in driven):
                return {"mirrored": True, "node_id": node, "driven": driven}
            return {"mirrored": False, "noop": True,
                    "why": "no holds-list change to mirror",
                    "node_id": node, "driven": driven}

        # Exit from blocked_hold/conflict_hold carrying a ruling: seed
        # the ruling receipt BEFORE the RESUME; its ledger:// ref is
        # recorded in the RESUME transition's note.
        ruling_note = ""
        if from_row.get("stage") in HOLD_STAGES and ruling_ref:
            receipt_id = _ruling_receipt_id(to_row, ruling_ref)
            seeded = seed_receipt(
                receipt_id, "swarm-ruling", "ruling",
                f"ruling_ref {ruling_ref} authorises exit from "
                f"{from_row.get('stage')} for phase "
                f"{to_row.get('phase_id')} (correlation "
                f"{to_row.get('correlation_id')})",
                correlation=to_row.get("correlation_id") or "")
            driven.append({"seed_receipt": receipt_id, "result": seeded})
            ruling_note = f"ledger://receipts/{receipt_id}"

        def drive_toward_phase(_: int) -> dict[str, Any] | None:
            nonlocal state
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
                digest = evidence_digest or \
                    (to_row.get("evidence") or {}).get("verifier_digest")
                if not digest:
                    why = ("LAND refused: no verifier_digest evidence "
                           "for the passed verdict")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True, "why": why,
                            "node_id": node, "driven": driven}
                receipt_id, detail = _phase_receipt(to_row, str(digest))
                seeded = seed_receipt(receipt_id, "swarm-phase-verifier",
                                      "passed", detail,
                                      correlation=to_row.get(
                                          "correlation_id") or "")
                driven.append({"seed_receipt": receipt_id,
                               "result": seeded})
                event = {"type": "LAND",
                         "evidenceRef": f"ledger://receipts/{receipt_id}"}
                result = _bridge_step(node, title, OWNER_PHASE, event)
                driven.append({"event": "LAND", "result": result})
                if result.get("refused"):
                    return {"mirrored": False, "refused": True,
                            "why": result.get("why", ""),
                            "node_id": node, "driven": driven}
                return {"mirrored": True, "node_id": node, "driven": driven}
            event = step["event"]
            if event["type"] == "RESUME" and ruling_note:
                event = {**event, "note": ruling_note}
            result = _bridge_step(node, title, OWNER_PHASE, event)
            driven.append({"event": event["type"], "result": result})
            if result.get("refused"):
                return {"mirrored": False, "refused": True,
                        "why": result.get("why", ""),
                        "node_id": node, "driven": driven}
            state = _read_state(node)
            return None

        outcome = kernel.first(drive_toward_phase, range(6))
        if outcome is not None:
            return outcome
        return {"mirrored": False, "node_id": node, "driven": driven,
                "why": "drive-toward did not converge in 6 steps"}
    except Exception as exc:
        if _replay:
            return {"mirrored": False, "error": str(exc)}
        return _outboxed({"op": "phase_transition", "from_row": from_row,
                          "to_row": to_row,
                          "evidence_digest": evidence_digest,
                          "ruling_ref": ruling_ref}, exc, outbox_dir)


def mirror_phase_transition(store: Any, from_row: dict[str, Any], to_row: dict[str, Any], *,
                            evidence_digest: str | None = None,
                            ruling_ref: str | None = None) -> dict[str, Any]:
    """Mirror one PhaseStateStore transition onto the continuum.

    `store` is the PhaseStateStore (its db directory is the outbox
    home). Never raises.
    """
    outbox_dir = Path(store.path).parent if store is not None else None
    try:
        return _mirror_phase(from_row, to_row,
                             evidence_digest=evidence_digest,
                             ruling_ref=ruling_ref, outbox_dir=outbox_dir)
    except Exception as exc:  # the hook must never break the transition
        return {"mirrored": False, "error": str(exc)}


# --- task mirror ----------------------------------------------------------------

def _task_verdict_rows(store: Any, after: dict[str, Any]) -> list[dict[str, Any]]:
    """Verdict rows whose signed envelope verifies for this task: only these are evidence for a landing."""
    if store is None:
        return []
    try:
        rows = [dict(r) for r in store.conn.execute(
            "SELECT * FROM verdicts WHERE task_id=? ORDER BY id", (after.get("task_id") or "",)).fetchall()]
        # Judged as of the transition, not of now: a replay can run after a verdict that was current then has lapsed.
        at = after.get("updated_at") or time.time()
        return [r for r in rows if store._check_row(after, str(r.get("gate")), r, at) == "ok"]
    except Exception:
        return []


def _envelope_digests(rows: list[dict[str, Any]]) -> list[str]:
    return [hashlib.sha256(str(env).encode("utf-8")).hexdigest()
            for row in rows if (env := row.get("envelope_json"))]


def _task_receipt(after: dict[str, Any], store: Any) -> tuple[str, str] | None:
    """(receipt_id, detail) for an APPROVED/DONE landing, or None when
    nothing resolvable exists (the caller records a refusal instead)."""
    task_id = after.get("task_id") or ""
    corr = after.get("correlation_id") or ""
    rows = _task_verdict_rows(store, after)
    digests = _envelope_digests(rows)
    notes = after.get("notes_json") or {}
    result = notes.get("result")
    if after.get("state") == "APPROVED":
        if not digests:
            return None
        joined = ",".join(digests)
        short = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
        detail = (f"signed gate verdict envelopes for task {task_id} "
                  f"(correlation {corr}); envelope digests: "
                  f"{', '.join(digests)}")
        return f"rcpt-swarm-{sanitise(corr)}-{sanitise(task_id)}-{short}", detail
    # DONE: recorded result and/or verdicts.
    parts = []
    if result:
        result_digest = hashlib.sha256(
            json.dumps(result, sort_keys=True).encode("utf-8")).hexdigest()
        parts.append(f"recorded result digest {result_digest}")
    if digests:
        parts.append(f"verdict envelope digests: {', '.join(digests)}")
    if not parts:
        return None
    seed = ";".join(parts)
    short = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    detail = f"task {task_id} (correlation {corr}) completion evidence: {seed}"
    return f"rcpt-swarm-{sanitise(corr)}-{sanitise(task_id)}-{short}", detail


def _mirror_task(before: dict[str, Any], after: dict[str, Any], *, reason: str = "",
                 store: Any = None, outbox_dir: Path | None = None,
                 _replay: bool = False) -> dict[str, Any]:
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
    driven: list[dict[str, Any]] = []
    try:
        state = _read_state(node)
        if not state.get("exists"):
            created = _bridge_create(node, title, OWNER_TASK)
            driven.append({"create": created})
            state = {"state": "proposed"}
        if before.get("state") == after.get("state"):
            return {"mirrored": False, "noop": True,
                    "why": "no state change", "node_id": node,
                    "driven": driven}

        def drive_toward_task(_: int) -> dict[str, Any] | None:
            nonlocal state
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
                receipt = _task_receipt(after, store)
                if receipt is None:
                    why = (f"LAND refused for task {after.get('task_id')}: "
                           f"no resolvable verdict/result evidence")
                    _adapter_log({"kind": "land_refusal", "node_id": node,
                                  "why": why}, outbox_dir)
                    return {"mirrored": False, "refused": True, "why": why,
                            "node_id": node, "driven": driven}
                receipt_id, detail = receipt
                seeded = seed_receipt(
                    receipt_id, "swarm-task-gate-verdicts",
                    str(after.get("state", "")).lower(), detail,
                    correlation=after.get("correlation_id") or "")
                driven.append({"seed_receipt": receipt_id,
                               "result": seeded})
                event = {"type": "LAND",
                         "evidenceRef": f"ledger://receipts/{receipt_id}"}
                result = _bridge_step(node, title, OWNER_TASK, event)
                driven.append({"event": "LAND", "result": result})
                if result.get("refused"):
                    return {"mirrored": False, "refused": True,
                            "why": result.get("why", ""),
                            "node_id": node, "driven": driven}
                return {"mirrored": True, "node_id": node, "driven": driven}
            event = step["event"]
            result = _bridge_step(node, title, OWNER_TASK, event)
            driven.append({"event": event["type"], "result": result})
            if result.get("refused"):
                return {"mirrored": False, "refused": True,
                        "why": result.get("why", ""),
                        "node_id": node, "driven": driven}
            state = _read_state(node)
            return None

        outcome = kernel.first(drive_toward_task, range(6))
        if outcome is not None:
            return outcome
        return {"mirrored": False, "node_id": node, "driven": driven,
                "why": "drive-toward did not converge in 6 steps"}
    except Exception as exc:
        if _replay:
            return {"mirrored": False, "error": str(exc)}
        db = str(store.path) if store is not None and getattr(store, "path", None) is not None else None
        return _outboxed({"op": "task_transition", "before": before,
                          "after": after, "reason": reason, "db": db}, exc, outbox_dir)


def mirror_task_transition(task_row_before: dict[str, Any], task_row_after: dict[str, Any], *,
                           reason: str = "", store: Any = None) -> dict[str, Any]:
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
