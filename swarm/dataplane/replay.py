"""CF-SWARM-21: reassemble a run's history into one ordered sequence, step through it, fork from it.

Replay only reads: a tool-call frame is data, nothing is executed. Sources that cannot be read become explicit
gap frames, and nothing after a gap can be forked.
"""
from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .. import runlog
from ..errors import ErrorCode, SwarmError
from ..redact import redact
from ..taskstore import SATISFIED_STATES
from .core import SOURCE, Actor, Plane, Record, each, ident

FEATURE = "CF-SWARM-21"
MAX_FRAMES = 5000
#: notes an attempt wrote; everything else was planned and goes with a fork
_RUNTIME_NOTES = frozenset({
    "result", "meta", "ingest_keys", "running", "running_deadline", "running_token", "sandbox_binding", "retry_after",
    "feedback", "verdicts_since", "lease_epoch", "worktree", "attempt_id", "checkpoints", "dispatch_ticket",
    "foreign_wait", "gate_stall", "hindsight", "intake_failures", "lease", "recall", "tool_usage_spent",
    "workbook_steps", "dry_run"})


@dataclass(frozen=True)
class SwarmReplayFrame:
    index: int
    ts: float
    source: str
    kind: str
    task_id: str | None
    detail: dict[str, Any]
    states: dict[str, str]
    matches_digest: bool


@dataclass(frozen=True)
class SwarmReplaySession:
    session_id: str
    run_id: str
    state: str
    frames: int
    gaps: int


def _digest(states: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(states, sort_keys=True).encode()).hexdigest()


def _session(record: Record) -> SwarmReplaySession:
    frames = record.data["frames"]
    return SwarmReplaySession(record.key, record.data["run_id"], record.state, len(frames),
                              sum(1 for f in frames if f["kind"] == "gap"))


def _gap(ts: float, source: str, why: str) -> dict[str, Any]:
    return {"ts": ts, "source": source, "kind": "gap", "task_id": None, "detail": {"reason": why}}


def _collect(plane: Plane, run_id: str) -> tuple[list[dict[str, Any]], int]:
    conn = plane.store.conn
    frames: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT t.id, t.task_id, t.from_state, t.to_state, t.actor, t.reason, t.ts FROM transitions t"
        " JOIN tasks k ON k.task_id=t.task_id WHERE k.correlation_id=? ORDER BY t.id", (run_id,)).fetchall()
    if not rows:
        raise SwarmError(ErrorCode.E_INPUT, f"no run {run_id!r}")
    frames.extend({"ts": ts, "source": "tasks", "kind": "task", "task_id": task_id,
                   "detail": {"from": from_state, "to": to_state, "actor": actor, "reason": reason}}
                  for _id, task_id, from_state, to_state, actor, reason, ts in rows)
    verdict_rows = conn.execute(
        "SELECT v.task_id, v.gate, v.verdict, v.ts FROM verdicts v JOIN tasks k ON k.task_id=v.task_id"
        " WHERE k.correlation_id=? ORDER BY v.id", (run_id,)).fetchall()
    frames.extend(
        {"ts": ts, "source": "verdicts", "kind": "gate", "task_id": task_id, "detail": {"gate": gate, "verdict": verdict}}
        for task_id, gate, verdict, ts in verdict_rows)
    events = [e for e in runlog.read_events(correlation_id=run_id, state_dir=plane.store.path.parent)
              if e.get("source") != SOURCE]
    def event_frame(event: dict[str, Any]) -> dict[str, Any]:
        try:
            ts = datetime.datetime.fromisoformat(str(event["ts"]).replace("Z", "+00:00")).timestamp()
            return {"ts": ts, "source": "events", "kind": str(event["type"]), "task_id": event.get("task_id"),
                    "detail": event.get("payload") or {}}
        except Exception:  # noqa: BLE001 - an unreadable event becomes a gap, never aborts assembly
            return _gap(0.0, "events", "run log event has a missing or unparseable timestamp")

    frames.extend(map(event_frame, events))
    frames.sort(key=lambda f: f["ts"])  # stable: the ledger keeps its own order within a tie
    if not events:
        frames.insert(0, _gap(frames[0]["ts"], "events", "no run log records for this run"))
    digest = hashlib.sha256(repr((rows, verdict_rows)).encode()).hexdigest()
    return frames, len(events), digest


def assemble(plane: Plane, run_id: str) -> SwarmReplaySession:
    """Merge the sources; idempotent per run and source watermark."""
    ident(run_id, "run_id")
    with plane.tx():
        collected, events, digest = _collect(plane, run_id)
        ledger = sum(1 for f in collected if f["source"] == "tasks")
        verdicts = sum(1 for f in collected if f["source"] == "verdicts")
        key = f"{run_id}:{ledger}.{events}.{verdicts}"
        existing = plane.get(FEATURE, key)
        if existing is not None and existing.data.get("digest") == digest:
            return _session(existing)
        if existing is not None:  # same counts, different content: rekey on the content digest
            key = f"{key}.{digest[:12]}"
            existing = plane.get(FEATURE, key)
            if existing is not None:
                return _session(existing)
        states: dict[str, str] = {}
        frames: list[dict[str, Any]] = []
        def fold(frame: dict[str, Any]) -> None:
            if frame["kind"] == "task":
                detail = frame["detail"]
                if detail["from"] is not None and states.get(frame["task_id"]) != detail["from"]:
                    frames.append({**_gap(frame["ts"], "tasks", f"missing transitions of {frame['task_id']}"),
                                   "digest": _digest(states)})
                states[frame["task_id"]] = detail["to"]
            frames.append({**frame, "detail": redact(frame["detail"]), "digest": _digest(states)})

        each(fold, collected)
        if len(frames) > MAX_FRAMES:
            frames = [*frames[:MAX_FRAMES], {**_gap(frames[MAX_FRAMES]["ts"], "replay", "truncated"),
                                             "digest": frames[MAX_FRAMES - 1]["digest"]}]
        record = plane.create(FEATURE, key, {"run_id": run_id, "frames": frames, "digest": digest})
        plane.move(record, "ready", actor="replay")
        plane.emit("swarm.run.replayed", {"run_id": run_id, "session_id": key, "frames": len(frames)},
                   correlation_id=run_id)
    return _session(record)


def open_cursor(plane: Plane, session_id: str, *, actor: Actor) -> SwarmReplaySession:
    with plane.tx():
        record = plane.require(FEATURE, session_id)
        if record.state == "ready":
            plane.move(record, "replaying", actor=actor.principal)
        elif record.state != "replaying":
            raise SwarmError(ErrorCode.E_CONTRACT, f"session is {record.state}")
    return _session(record)


def release_cursor(plane: Plane, session_id: str, *, actor: Actor) -> SwarmReplaySession:
    with plane.tx():
        record = plane.require(FEATURE, session_id)
        plane.move(record, "ready", actor=actor.principal)
    return _session(record)


def _states_at(frames: list[dict[str, Any]], index: int) -> dict[str, str]:
    states: dict[str, str] = {}
    states.update({f["task_id"]: f["detail"]["to"] for f in frames[: index + 1] if f["kind"] == "task"})
    return states


def _at(record: Record, index: int) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = record.data["frames"]
    if record.state != "replaying":
        raise SwarmError(ErrorCode.E_CONTRACT, "request a cursor first")
    if not 0 <= index < len(frames):
        raise SwarmError(ErrorCode.E_INPUT, f"frame {index} is out of range")
    return frames


def frame(plane: Plane, session_id: str, index: int) -> SwarmReplayFrame:
    frames = _at(plane.require(FEATURE, session_id), index)
    raw = frames[index]
    states = _states_at(frames, index)
    return SwarmReplayFrame(index, raw["ts"], raw["source"], raw["kind"], raw["task_id"], raw["detail"], states,
                            _digest(states) == raw["digest"])


def fork(plane: Plane, session_id: str, index: int, *, actor: Actor) -> str:
    """Start a new run holding the work that was unfinished at `index`; returns its correlation id."""
    if not (actor.human or actor.principal == "A01"):
        raise SwarmError(ErrorCode.E_POLICY, "forking needs the permission to start a run")
    with plane.tx():
        record = plane.require(FEATURE, session_id)
        frames = _at(record, index)
        if any(f["kind"] == "gap" for f in frames[: index + 1]):
            raise SwarmError(ErrorCode.E_POLICY, "a run cannot be forked from a frame after a gap")
        states = _states_at(frames, index)
        run_id = f"{record.data['run_id']}.fork-{_digest(states)[:8]}-{index}"
        pending = [t for t, s in states.items() if s not in SATISFIED_STATES and s != "CANCELLED"]
        suffix = f"fork-{index}-{_digest(states)[:8]}"
        names = {t: f"{t}.{suffix}" for t in pending}
        tasks = {t: plane.store.get(t) for t in pending}
        # a lane still to be done needs its own branch: git checks one branch out in one worktree only
        branches = {b: f"{b}.{suffix}" for t in tasks.values() if (b := t["notes_json"].get("branch"))}

        def planned(notes: dict[str, Any]) -> dict[str, Any]:
            kept = {k: v for k, v in notes.items() if k not in _RUNTIME_NOTES}
            if "gate_for" in kept:
                kept["gate_for"] = [names[t] for t in kept["gate_for"] if t in names]
                if not kept["gate_for"]:
                    del kept["gate_for"]  # a gate over nothing would run vacuously or stick
            if "branch" in kept:
                kept["branch"] = branches.get(kept["branch"], kept["branch"])
            if "merge_branches" in kept:
                kept["merge_branches"] = [branches.get(b, b) for b in kept["merge_branches"]]
            return kept

        def copy(pair: tuple[str, str]) -> None:
            old, new = pair
            task = tasks[old]
            plane.store.create(
                notes=planned(task["notes_json"]), max_attempts=task["max_attempts"],
                task_id=new, correlation_id=run_id, capability=task["capability"], title=task["title"],
                inputs=task["inputs"], acceptance=task["acceptance"], budget=task["budget"],
                risk_class=task["risk_class"], priority=task["priority"], agent_id=task["agent_id"],
                depends_on=[names[d] for d in task["depends_on"] if d in names])
            plane.store.transition(new, "VALIDATED", actor=actor.principal)
            plane.store.transition(new, "PLANNED", actor=actor.principal)

        each(copy, names.items())
        # Forked tasks name remapped branches; create them in the repo when it is a checkout.
        import subprocess
        repo = plane.store.path.parent.parent
        for old_branch, new_branch in branches.items():
            subprocess.run(["git", "-C", str(repo), "branch", new_branch, old_branch], capture_output=True, check=False)
        record.data["forked_run"] = run_id
        plane.move(record, "forked", actor=actor.principal)
        plane.emit("swarm.run.forked", {"session_id": session_id, "run_id": run_id, "frame": index}, correlation_id=run_id)
    return run_id
