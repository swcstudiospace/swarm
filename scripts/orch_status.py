#!/usr/bin/env python3
"""A01 — swarm status, task transitions and task.status ingestion.

python3 scripts/orch_status.py                              # table for latest correlation
python3 scripts/orch_status.py --correlation-id <id> --json
python3 scripts/orch_status.py --transition T7f3a-be IN_PROGRESS --reason "lease granted"
python3 scripts/orch_status.py --ingest result.json         # task.result payload from an agent
python3 scripts/orch_status.py --verify <corr>        # X6 proof verdict (read-only; never writes state)
"""

from __future__ import annotations
import argparse
import functools
import json
import logging
import os
import re
import shlex
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import AgentScript, Ctx, check_task_id  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402
from swarm.runlog import read_events  # noqa: E402
from swarm.paths import latest_correlation, swarm_dir  # noqa: E402
from swarm.errors import SwarmError, ErrorCode  # noqa: E402
from swarm.results import parse_result, validate_result, apply_result, reconcile, reject, check_manual_transition  # noqa: E402
from swarm.observability import emit_inline_transition  # noqa: E402
from swarm import substrate_lease  # noqa: E402
from swarm import engine_select  # noqa: E402


def ingest(store: TaskStore, path: Path, ctx, *, approve: bool = True) -> dict:
    """task.result file → shared swarm.results path (same as the headless runner).

    approve=False (--advisory) saves the result and skips the APPROVED/DONE step. A keyless
    Cursor session uses it so a task with no required gates stays IN_REVIEW instead of
    raising E-POLICY after the result is already stored.
    """
    result = parse_result(path.read_text(encoding="utf-8"))
    tid = ctx.task_id or (result or {}).get("task_id")
    if not isinstance(tid, str):
        ctx.emit("task.result.rejected", {"task_id": None, "mode": "ingest", "reason": "no task_id in result"})
        raise SwarmError(ErrorCode.E_CONTRACT, "task.result has no task_id (use --task-id or include task_id)")
    try:
        task = store.get(tid)
    except SwarmError as e:
        raise SwarmError(ErrorCode.E_INPUT, f"unknown task {tid}", task_id=tid) from e
    try:
        result = validate_result(result, task_id=tid)
        state = apply_result(
            store,
            task,
            agent_id=result.get("agent_id") or task["agent_id"] or "agent",
            result=result,
            meta={"ingest": str(path)},
            emit=ctx.emit,
            mode="ingest",
        )
    except SwarmError as e:
        if e.code is ErrorCode.E_CONTRACT:
            reject(store, tid, attempt=task["attempt"], reason=str(e), mode="ingest", emit=ctx.emit)
        raise
    log = reconcile(store, task["correlation_id"], ctx.emit, approve=approve)
    t = store.get(tid)
    emit_inline_transition(store, t, task["state"], t["state"], reason=f"ingest {path.name}", root=ctx.root)
    return {"status": "ok", "task": t, "reconcile": log, "summary": f"ingested task.result for {tid} → {state} (now {t['state']})"}


def finish_transition(
    store: TaskStore,
    ctx: Ctx,
    tid: str,
    *,
    before: str,
    reason: str,
    events: Callable[[dict[str, Any]], list[tuple[str, dict[str, Any], str | None]]],
) -> dict[str, Any]:
    """What follows a committed manual transition, in one order for the Python path and for the replay of a Rust answer.

    A lease the runner mirrored in notes.lease is released (CANCELLED, FAILED, …) or completed (DONE) now, by its lease_id and
    with the agent's token for this workspace (--root, the runner's --repo), rather than left to lapse; a no-op when the
    substrate is off or nothing is held (LEASE-07). While a runner still works the task (notes.running) it is left to that
    runner, which stops the session first. The task returned carries the mirrored lease_id; runlog.emit drops it from the event
    (no lease_id in the log). Then the run events that are the in-session counterpart of Telemetry's: `swarm.run.state` and
    `swarm.run.finished` for the move from `before`, and the `events` for the task row after the move, each as
    (type, payload, task_id or None). TaskStore's observer has refreshed live.json by then (the replay does that itself).
    """
    substrate_lease.settle_mirrored(store, tid, emit=ctx.emit, workspace=ctx.root)
    t = store.get(tid)
    emit_inline_transition(store, t, before, t["state"], reason=reason, root=ctx.root)
    for event_type, payload, task_id in events(t):
        # The closed set of this route: a manifest cannot make the selector write another type into the run log, and the literal
        # name keeps the emit site visible to the substrate-tee scanner (tests/test_substrate_tee.py).
        if event_type != "task.transition":
            raise SwarmError(ErrorCode.E_CONTRACT, "effects manifest names an event type this route does not emit")
        ctx.emit("task.transition", payload, task_id=task_id)
    return t


def run(args, ctx) -> dict:
    if args.history:
        return _history(args.history, ctx)
    if args.verify is not None:
        return _verify(args.verify or None, ctx)
    if getattr(args, "waiting", False):
        return _waiting(ctx)
    if getattr(args, "cross_project", False):
        return _cross_project(ctx)
    if args.transition or args.ingest:
        return _write(args, ctx)
    return _status(ctx)


def _waiting(ctx) -> dict:
    """SW-9: every waiting node of the run, explained by project + state.

    A Python-only mode by design: the default read route's bytes are
    frozen against the Rust engine, whose read grammar does not know
    `--waiting` (an unknown flag routes the call to Python). Reads
    the same evidence `swarm.waiting` defines; never creates a store.
    """
    import time as _wait_time

    from swarm import waiting as _waiting_mod

    corr = ctx.correlation_id or latest_correlation(ctx.root)
    store = _open_read_store(ctx.root)
    tasks = store.list(correlation_id=corr) if store is not None else []
    rows = _waiting_mod.explain_waiting(tasks, now_s=_wait_time.time())
    lines = []
    for w in rows:
        line = f"waiting: {w['task_id']} on {w['kind']}/{w['project']} ({w['foreign_state']})"
        if w.get("burn_s") is not None:
            line += f" burn={w['burn_s']:.0f}s"
        lines.append(line)
    return {
        "status": "ok",
        "correlation_id": corr,
        "waiting": rows,
        "summary": "\n".join(lines) if lines else "no waiting nodes",
    }

def _cross_project(ctx) -> dict:
    """SP-8: one answer across active graphs (running, waiting with SW-9 reasons + foreign attribution, blocked).

    A Python-only mode by design, like `--waiting`: the default read
    route's bytes are frozen against the Rust engine, whose read grammar
    does not know `--cross-project` (an unknown flag routes the call to
    Python). Assembled from the Task Store by `live_truth.cross_project_view`;
    never reads `live.json` files and never raises (a missing store yields an
    empty, stale-labelled answer).
    """
    from swarm import live_truth

    return live_truth.cross_project_view(ctx.root)


def _open_read_store(root: str | Path | None) -> TaskStore | None:
    """The Task Store of a read route, opened read-only, or None when there is no Task Store file yet. A read route creates
    nothing (no store, no .gitignore, no sidecar); a path that is there but is not a usable store fails explicitly."""
    path = swarm_dir(root) / "tasks.db"
    return TaskStore(path, read_only=True) if path.exists() else None


def _history(task_id: str, ctx) -> dict:
    store = _open_read_store(ctx.root)
    if store is None:
        raise SwarmError(ErrorCode.E_INPUT, "unknown task for history.task_id")
    try:
        store.get(task_id)
    except SwarmError as exc:
        # Named without the id, as the Rust wire answers (review F17): the caller has the id.
        raise SwarmError(ErrorCode.E_INPUT, "unknown task for history.task_id") from exc
    return {
        "status": "ok",
        "task_id": task_id,
        "history": store.history(task_id),
        "verdicts": store.latest_verdicts(task_id),
        "missing_gate_reasons": store.missing_gate_reasons(task_id),
        "summary": f"history for {task_id}",
    }


def _write(args, ctx) -> dict:
    store = TaskStore(root=ctx.root)

    if args.transition:
        tid, state = args.transition
        if ctx.dry_run:
            return {"status": "ok", "summary": f"dry-run: would transition {tid} → {state}"}
        check_manual_transition(store, tid, state)  # T-05-31: a gate task reaches IN_REVIEW only through an ingest
        before = store.get(tid)["state"]
        store.transition(tid, state, actor="A01", reason=args.reason or "manual")
        t = finish_transition(
            store,
            ctx,
            tid,
            before=before,
            reason=args.reason or "manual",
            events=lambda row: [("task.transition", {"task_id": tid, "state": row["state"], "reason": args.reason}, None)],
        )
        return {"status": "ok", "task": t, "summary": f"{tid} → {t['state']}"}

    return ingest(store, Path(args.ingest), ctx, approve=not args.advisory)


def _capability_state() -> dict:
    """Store capability map state for the status payload (X1, read-only).

    Never refreshes the map here (PLAN: refresh at plan time + on outcomes
    only - a status read must not hot-poll). All seven functions are always
    present, defaulting to unknown when the sibling
    ``swarm/store_capabilities.py`` is absent or a state is unreadable, so
    the shape is env-independent. Status is ok iff at least one function
    state is known (non-unknown), else unknown. Never raises.
    """
    try:
        try:
            from swarm import store_capabilities as caps
        except Exception:  # noqa: BLE001 - sibling unit not landed yet
            caps = None
        functions: dict[str, str] = {
            "index": "unknown",
            "ledger": "unknown",
            "cache": "unknown",
            "memory": "unknown",
            "docs": "unknown",
            "embeddings": "unknown",
            "anchor": "unknown",
        }
        if caps is not None:
            for attr in ("for_planning", "labels"):
                fn = getattr(caps, attr, None)
                if not callable(fn):
                    continue
                try:
                    got = fn()
                except Exception:  # noqa: BLE001 - a map read never breaks the status route
                    continue
                if isinstance(got, dict):
                    nested = got.get("functions")
                    states = nested if isinstance(nested, dict) else got
                    for func in functions:
                        raw = states.get(func)
                        if isinstance(raw, str) and raw:
                            functions[func] = raw.rpartition(": ")[2].strip() if ": " in raw else raw
                    break
        status = "ok" if any(state != "unknown" for state in functions.values()) else "unknown"
        payload: dict[str, Any] = {"status": status, "functions": functions}
        try:
            from swarm import recall as swarm_recall

            plan = swarm_recall.planning_state()
        except Exception:  # noqa: BLE001 - recall planning state is advisory
            plan = None
        if isinstance(plan, dict):
            payload["recall_planning"] = {"proceed": bool(plan.get("proceed", True)), "reason": plan.get("reason")}
        else:
            payload["recall_planning"] = {"proceed": True, "reason": None}
        return payload
    except Exception:  # noqa: BLE001 - capabilities never break the status route
        return {
            "status": "unknown",
            "functions": {
                "index": "unknown",
                "ledger": "unknown",
                "cache": "unknown",
                "memory": "unknown",
                "docs": "unknown",
                "embeddings": "unknown",
                "anchor": "unknown",
            },
            "recall_planning": {"proceed": True, "reason": None},
        }


def _status(ctx) -> dict:
    corr = ctx.correlation_id or latest_correlation(ctx.root)
    db = swarm_dir(ctx.root) / "tasks.db"
    store = _open_read_store(ctx.root)
    tasks = store.list(correlation_id=corr) if store is not None else []
    where = {"db": str(db), "swarm_dir": str(db.parent)}  # D-04: absolute, cwd-independent
    # SP-8 additive convergence: the loop's derived live state, fail-open. A
    # missing store yields the stale-labelled document, never an exception.
    try:
        from swarm import live_truth as _live_truth

        live_doc, live_stale, _live_reason = _live_truth.derive_live_truth_or_stale(ctx.root, correlation_id=corr)
    except Exception:  # noqa: BLE001 - the derived live view never breaks the status route
        live_doc, live_stale = None, True
    if not tasks or store is None:  # no Task Store file yet (none is created), or no task for this correlation
        try:  # X4 presence (advisory): no lanes, so the block is static; never fails status
            import time as _presence_time
            from swarm import presence as _presence
            _empty_presence = _presence.presence_block([], [], _presence_time.time())
        except Exception as exc:  # noqa: BLE001 - fail-open: status answers without presence
            _empty_presence = {"status": "unavailable", "reason": f"{type(exc).__name__}", "summary": "presence: unavailable"}
        return {
            "status": "ok",
            "correlation_id": corr,
            "tasks": [],
            "capabilities": _capability_state(),
            "presence": _empty_presence,
            "live": live_doc,
            "live_stale": live_stale,
            **where,
            "summary": "no tasks (run orch_plan.py first)",
        }
    ready = {t["task_id"] for t in store.ready(corr)}
    rows, counts = [], {}
    for t in tasks:
        counts[t["state"]] = counts.get(t["state"], 0) + 1
        verdicts = {g: v["verdict"] for g, v in store.latest_verdicts(t["task_id"]).items()}
        rows.append(
            {
                "task_id": t["task_id"],
                "agent": t["agent_id"],
                "state": t["state"],
                "depth": t["dag_depth"],
                "attempt": t["attempt"],
                "rework": t["rework_loops"],
                "ready": t["task_id"] in ready,
                "gates_required": store.required_gates(t["task_id"]),
                "verdicts": verdicts,
                "missing_gates": store.missing_gates(t["task_id"]) if t["state"] == "IN_REVIEW" else [],
                "depends_on": t["depends_on"],
                "outputs": len(t["outputs"]),
            }
        )
    escalated = [r["task_id"] for r in rows if r["state"] == "ESCALATED"]
    done = all(r["state"] in ("DONE", "CANCELLED") for r in rows)
    lines = [f"{'TASK':<14}{'AGENT':<7}{'STATE':<19}{'ATT':<4}{'RW':<3}{'READY':<6}{'GATES'}"]
    for r in rows:
        gates = ",".join(f"{g}={r['verdicts'].get(g, '·')}" for g in r["gates_required"]) or "-"
        lines.append(
            f"{r['task_id']:<14}{r['agent'] or '?':<7}{r['state']:<19}{r['attempt']:<4}{r['rework']:<3}"
            f"{'yes' if r['ready'] else '':<6}{gates}"
        )
    lines.append(f"\ncounts: {counts}   escalated: {escalated or 'none'}   complete: {done}")
    try:  # X4 presence (advisory): per-graph lane liveness; never blocks dispatch, never fails status
        import time as _presence_time
        from swarm import presence as _presence
        _presence_tasks = [
            {"task_id": t["task_id"], "agent_id": t.get("agent_id"), "notes_json": t.get("notes_json") or {}}
            for t in tasks
        ]
        _presence_events = read_events(correlation_id=corr, root=ctx.root)
        presence = _presence.presence_block(_presence_tasks, _presence_events, _presence_time.time())
        event_count = len(_presence_events)
    except Exception as exc:  # noqa: BLE001 - fail-open: status answers without presence
        presence = {"status": "unavailable", "reason": f"{type(exc).__name__}", "summary": "presence: unavailable"}
        event_count = 0
    lines.append(presence.get('summary', 'presence: unavailable'))
    for _cand in presence.get("waiting_on_lane") or []:
        _detail = _cand.get("detail") if isinstance(_cand, dict) else None
        if isinstance(_detail, dict):
            lines.append(
                f"  waiting-on-lane: {_detail.get('lane')} (graph {_detail.get('graph')}, "
                f"last seen {_detail.get('last_seen_age_s')}s ago)"
            )
    return {
        "status": "ok",
        "correlation_id": corr,
        "tasks": rows,
        "counts": counts,
        "escalated": escalated,
        "complete": done,
        "events": event_count,
        "capabilities": _capability_state(),
        "presence": presence,
        "live": live_doc,
        "live_stale": live_stale,
        **where,
        "summary": "\n".join(lines),
    }


def _ledger_proof():
    """The X6 ledger read surface (`swarm.ledger_proof.collect/verify`) when it has landed, else None.

    Fail-open: an absent or shapeless surface is not a verify failure — the proof falls back to the
    local run log and Task Store, labeled `local-only` (the X6 card dependency names the missing surface).
    """
    try:
        from swarm import ledger_proof as mod  # noqa: E402
    except Exception:  # noqa: BLE001 - the surface has not landed (or is broken); local-only proof
        return None
    if not all(callable(getattr(mod, name, None)) for name in ("collect", "verify")):
        return None
    return mod


def _verify(target: str | None, ctx) -> dict:
    """Proof verdict for one correlation (X6 ledger audit spine, verify mode only).

    Read-only: the Task Store opens read-only (or not at all), the local run log is only read, and no
    transition, ingest or dispatch ever runs here. The verdict names its source: `ledger` when the
    `swarm.ledger_proof` read surface answers, else `local-only` — local records carry no hash/prev
    fields (the X6 verified gap), so a local proof is order/coverage only and is never "chain intact".
    Fail-open: an unreachable ledger reports `unverifiable` with the X1 ledger mark, never `intact`.
    """
    if target:
        check_task_id(target, "correlation id")
    corr = target or ctx.correlation_id or latest_correlation(ctx.root)
    db = swarm_dir(ctx.root) / "tasks.db"
    events = read_events(correlation_id=corr, root=ctx.root)
    store = _open_read_store(ctx.root)
    tasks = store.list(correlation_id=corr) if store is not None else []
    gate_verdicts: dict[str, dict[str, str]] = {}
    transitions: dict[str, list[dict[str, Any]]] = {}
    for t in tasks:
        tid = t["task_id"]
        try:
            latest = store.latest_verdicts(tid)
        except Exception:  # noqa: BLE001 - verify reports what is recorded; a broken row is not proof
            latest = {}
        gate_verdicts[tid] = {g: (r.get("verdict", "?") if isinstance(r, dict) else "?") for g, r in latest.items()}
        try:
            hist = store.history(tid)
        except Exception:  # noqa: BLE001 - same: report, do not fail the proof
            hist = []
        rows: list[dict[str, Any]] = []
        for h in hist:
            if isinstance(h, dict):
                rows.append({k: h[k] for k in ("from_state", "to_state", "actor", "reason", "ts") if k in h})
            else:
                rows.append({"row": str(h)})
        transitions[tid] = rows
    seen: dict[str, int] = {}
    type_counts: dict[str, int] = {}
    for e in events:
        etype = e.get("type", "?")
        type_counts[etype] = type_counts.get(etype, 0) + 1
        mid = e.get("msg_id")
        if isinstance(mid, str):
            seen[mid] = seen.get(mid, 0) + 1
    duplicates = sorted(m for m, n in seen.items() if n > 1)
    verdict = "local-only"
    chain_state = "local-only-no-chain (records carry no hash/prev; order and coverage only)"
    gaps: list[str] = []
    if duplicates:
        gaps.append(f"duplicate delivery: {len(duplicates)} msg_id(s) seen more than once")
    ledger: dict[str, Any] = {
        "status": "absent",
        "reason": "swarm.ledger_proof read surface not landed (X6 card dependency)",
    }
    source = "local-only"
    mod = _ledger_proof()
    if mod is not None:
        try:  # the probed events_query branch (PLAN): collect by keyword, then branch on the envelope
            envelope = mod.collect(corr, root=ctx.root, source="ledger")
            if isinstance(envelope, dict) and envelope.get("state") != "ok":
                # the ledger answered but holds no proof (off/unreachable/error/...): keep the
                # local-only verdict and source, mark the ledger record, and fall through to the
                # empty-source check below.
                reason = str(envelope.get("reason") or envelope.get("state") or "unavailable")
                ledger = {"status": "unavailable", "reason": reason, "x1_ledger": "unavailable"}
            else:
                ledger_events = envelope.get("events", []) if isinstance(envelope, dict) else envelope
                proved = mod.verify(ledger_events if isinstance(ledger_events, list) else [])
                if isinstance(proved, dict):
                    verdict = str(proved.get("verdict", "unverifiable"))
                    chain_state = str(proved.get("chain_state", verdict))
                    raw_gaps = proved.get("gaps", [])
                    gaps = [str(g) for g in raw_gaps] if isinstance(raw_gaps, list) else [str(raw_gaps)]
                elif isinstance(proved, str):
                    verdict, chain_state = proved, proved
                else:
                    verdict, chain_state = "unverifiable", "unverifiable (unexpected ledger_proof.verify shape)"
                source = "ledger"
                ledger = {"status": "ok", "events": len(ledger_events) if isinstance(ledger_events, list) else 0}
        except Exception:  # noqa: BLE001 - fail-open: an unreachable ledger never reads as intact
            verdict = "unverifiable"
            chain_state = "unverifiable (ledger unreachable; local records carry no hash/prev)"
            ledger = {"status": "unreachable", "reason": "ledger_proof.collect raised", "x1_ledger": "unreachable"}
    if source == "local-only" and not events and not tasks:
        verdict = "unverifiable"
        chain_state = "unverifiable (empty source: no local events and no tasks for this correlation)"
    lines = [
        f"proof verdict for {corr or '(all correlations)'}: {verdict} (source: {source})",
        f"chain: {chain_state}",
        f"events: {len(events)} local record(s)" + (f" {type_counts}" if type_counts else ""),
    ]
    if gaps:
        lines.append("gaps: " + "; ".join(gaps))
    for tid in sorted(gate_verdicts):
        lines.append(f"  {tid}: verdicts={gate_verdicts[tid] or 'none recorded'}"
                     f" transitions={len(transitions.get(tid, []))}")
    lines.append("ledger: " + ledger["status"] + (f" ({ledger['reason']})" if ledger.get("reason") else ""))
    return {
        "status": "ok",
        "correlation_id": corr,
        "source": source,
        "verdict": verdict,
        "chain_state": chain_state,
        "gaps": gaps,
        "duplicate_msg_ids": duplicates,
        "events": len(events),
        "event_types": type_counts,
        "gate_verdicts": gate_verdicts,
        "transitions": transitions,
        "ledger": ledger,
        "capabilities": _capability_state(),
        "db": str(db),
        "swarm_dir": str(db.parent),
        "summary": "\n".join(lines),
    }


_NEGATIVE_NUMBER = re.compile(r"^-\d+$|^-\d*\.\d+$")


class _TransitionAction(argparse.Action):
    """`--transition` takes exactly two plain values, on every argparse version.

    Older argparse leaves an option-looking token after `--transition` alone
    (so `--transition T-1 --json` fails with `expected 2 arguments`); newer
    argparse consumes it as the second value. The committed
    `transition_args.json` pins the older verdicts, so the option enforces
    them itself: any consumed value the old parser would never have treated
    as a value — starting with `-`, longer than one character, not a negative
    number (this parser defines no negative-like options, so `-5` was
    positional) and containing no space (a space made it positional too, e.g.
    `- DONE`) — is refused with the exact historical message. Values the old
    parser consumed keep the default store semantics.
    """

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None = None
    ) -> None:
        items = values if isinstance(values, list) else [values]
        for value in items:
            if (
                isinstance(value, str)
                and value.startswith("-")
                and len(value) > 1
                and " " not in value
                and _NEGATIVE_NUMBER.match(value) is None
            ):
                parser.error(f"argument {option_string or '--transition'}: expected 2 arguments")
        setattr(namespace, self.dest, values)


def add_args(p):
    p.add_argument("--repo", dest="root", default=argparse.SUPPRESS, help="alias of --root (same flag as swarm_run.py --repo)")
    p.add_argument("--transition", nargs=2, metavar=("TASK_ID", "STATE"), action=_TransitionAction, help="A01-only legal transition")
    p.add_argument("--reason", default="")
    p.add_argument("--ingest", help="path to a task.result JSON (swarm/schemas/task.result.v1.json) from an agent")
    p.add_argument("--advisory", action="store_true", help="with --ingest, save the result and do not transition it to APPROVED or DONE")
    p.add_argument("--verify", nargs="?", const="", default=None, metavar="CORR",
                   help="verify mode only: print the X6 proof verdict for CORR (else the current correlation); read-only")
    p.add_argument("--history", metavar="TASK_ID")
    p.add_argument("--waiting", action="store_true", help="SW-9: explain every waiting node by project + state (Python-only mode)")
    p.add_argument("--cross-project", action="store_true", help="SP-8: one answer across active graphs (running, waiting, blocked) (Python-only mode)")


# GSD_ENGINE selector (U12.6, OD-1; Phase 14.3 R5). The flow (resolution order, binary lookup, outer timeout, fallback policy, the
# write outcome table) is swarm/engine_select.py; this file holds what is specific to orch_status: the two routes below, their default
# engine rows, the argv grammars the binary serves, the key grants of each environment route and the effects replay of a committed
# transition. Resolution order: SWARM_PURE_PYTHON=1 is Python; GSD_ENGINE=python is Python; `rust` is explicit (every call goes to the
# gsd_engine binary, which is required: E-DEP exit 2 when none is found); unset or empty is DEFAULT_ENGINE; any other value is E-INPUT.
# A call resolved through DEFAULT_ENGINE reaches the binary only when a binary is found and rust_serves(argv) holds; otherwise Python
# answers, silently. E-TIMEOUT is never retried and never falls back (D-P5-21). The whole call is bounded by RUST_CALL_TIMEOUT_S
# (660 s: the binary has its own 600 s deadline, which does not cover its start-up or its stdin read); GSD_RUST_TIMEOUT_S, when set to
# a positive integer (seconds), overrides it; tests use that to keep the timeout short.
# The `--transition` route is a write (Phase 14.5 U3.2b). It resolves in the same order, but an unset or empty GSD_ENGINE means
# DEFAULT_ENGINE_WRITE, and a default-resolved call reaches the binary only when rust_serves_write(argv) holds. A write is
# never run twice: run_rust_write answers from a table (see engine_select.run_write) in which Python answers only when the binary
# says that nothing was written, and any answer that leaves the outcome unknown is refused with a typed E-INTERNAL.
# The binary is started with an explicit allowlist of environment names (BINARY_ENV_NAMES); signing-key variables only for a transition to
# APPROVED, whose child also starts with core dumps off (RLIMIT_CORE 0, `_no_core_dumps`).
DEFAULT_ENGINE = "python"  # the engine an unset or empty GSD_ENGINE resolves to for the read routes; "python" or "rust"
RUST_ENV_KEYS = ("SWARM_DIR", "SWARM_TASK_ID", "SWARM_CORRELATION_ID")
# The generic parts of the selector, under the names that tests, the parity harness and the docs import from this file.
RUST_CALL_TIMEOUT_S = engine_select.RUST_CALL_TIMEOUT_S
RUST_FALLBACK_CODES = engine_select.RUST_FALLBACK_CODES
BINARY_ENV_NAMES = engine_select.BINARY_ENV_NAMES  # what a process needs plus GSD_RUST_BACKEND (security review F-2, D-P24, design item 13)
RELEASE_BINARY = engine_select.RELEASE_BINARY
_no_core_dumps = engine_select.no_core_dumps
_rust_timeout_s = engine_select.rust_timeout_s
# flags of the read grammar that take a value (crates/gsd-route/src/lib.rs `parse_orch_status_read`)
READ_VALUE_FLAGS = frozenset({"--root", "--repo", "--correlation-id", "--task-id", "--history"})
DEFAULT_ENGINE_WRITE = "python"  # the engine an unset or empty GSD_ENGINE resolves to for the --transition route; "python" or "rust"
DEFAULT_ENGINE_INGEST = "python"  # the same, for --ingest; a flip of one route does not flip the other
# flags of the --transition write grammar that take a value; --repo is --root's alias, so a call names the pair once
WRITE_VALUE_FLAGS = frozenset({"--root", "--repo", "--correlation-id", "--task-id", "--reason"})
# Signing material is a per-route grant (ROUTE_KEY_ENV): a transition to APPROVED and every ingest verify signatures, so
# those alone receive the key policy's variables, and every other route receives none.
SIGNING_KEY_ENV = frozenset(
    {"SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE", "SWARM_ALLOW_INSECURE_DEV_KEY", "SWARM_REQUIRE_KEY"}
)
# What `KeyMaterial::from_env` reads (crates/gsd-envelope/src/keys.rs `Environment::read`) beyond HOME: the five signing variables,
# SWARM_AGENT_SESSION (it changes how a key-file reference is read) and XDG_CONFIG_HOME (the conventional key-file path). Without
# a reference the binary would answer "no signing key configured" where Python loads the file, so these must arrive together.
APPROVED_KEY_ENV = SIGNING_KEY_ENV | {"SWARM_AGENT_SESSION", "XDG_CONFIG_HOME"}
ROUTE_KEY_ENV: dict[str, frozenset[str]] = {
    "list": frozenset(),
    "history": frozenset(),
    "transition": frozenset(),
    "transition-approved": APPROVED_KEY_ENV,
    "ingest": APPROVED_KEY_ENV,
}
POST_KINDS = frozenset({"live_refresh", "lease_settle", "inline_transition"})

SCRIPT = AgentScript("A01", "orch_status", run, description=__doc__, add_args=add_args)


def rust_serves(argv: list[str]) -> bool:
    """True exactly for the argv the gsd_engine binary serves: the read-only `--json` grammar of `parse_orch_status_read`.

    `argv` is the full argv the selector forwards. Accepted: `--json` (no inline value), `--dry-run` (no inline value) and
    the value flags of READ_VALUE_FLAGS with either `--flag=value` or `--flag value` (a separate value must not start with
    `-`), and `--json` at least once. Everything else is refused: a positional, an unknown or abbreviated flag, `--transition`,
    `--ingest`, `--advisory`, `--reason`, a missing value. The binary answers those with exit 2 E-DEP.
    """
    json_seen = False
    index = 0
    while index < len(argv):
        head, equals, _ = argv[index].partition("=")
        has_inline = bool(equals) and head.startswith("--")  # `--flag=value`; any other `=` belongs to an unknown token
        name = head if has_inline else argv[index]
        if name in ("--json", "--dry-run"):
            if has_inline:
                return False
            json_seen = json_seen or name == "--json"
        elif name in READ_VALUE_FLAGS:
            if not has_inline:
                index += 1
                if index >= len(argv) or argv[index].startswith("-"):
                    return False
        else:
            return False
        index += 1
    return json_seen


class WriteCall(NamedTuple):
    """A `--transition` call inside the grammar the binary serves, as `parse_write_argv` read it (argparse is the oracle in tests)."""

    target: str
    state: str
    reason: str
    root: str
    dry_run: bool
    task_id: str | None
    correlation_id: str | None


def parse_write_argv(argv: list[str]) -> WriteCall | None:
    """The call `argv` makes when it is exactly the `--transition` grammar the gsd_engine binary serves, else None.

    The grammar: `--transition TASK_ID STATE` once (both non-empty and not starting with `-`, no inline value), `--json` at least
    once, `--dry-run` (flags without an inline value) and each of `--root`/`--repo` (one slot), `--correlation-id`, `--task-id`,
    `--reason` at most once, as `--flag=value` or `--flag value` (a separate value must not start with `-`; it may be empty).
    Everything else is refused: `--ingest`, `--history`, `--advisory`, an unknown or abbreviated flag, a positional, a repeated
    value flag, a missing value. A refused argv under the default engine never starts the binary. Written by hand, not with
    argparse: argparse is the oracle the tests compare it with. SWARM_TASK_ID and SWARM_CORRELATION_ID are the defaults of
    the id flags, as in AgentScript.parser.
    """
    json_seen = dry_run = False
    transition: tuple[str, str] | None = None
    values: dict[str, str] = {}
    index = 0
    while index < len(argv):
        head, equals, inline = argv[index].partition("=")
        has_inline = bool(equals) and head.startswith("--")  # `--flag=value`; any other `=` belongs to an unknown token
        name = head if has_inline else argv[index]
        if name in ("--json", "--dry-run"):
            if has_inline:
                return None
            json_seen = json_seen or name == "--json"
            dry_run = dry_run or name == "--dry-run"
        elif name == "--transition":
            pair = argv[index + 1 : index + 3]
            if has_inline or transition is not None or len(pair) != 2 or any(not part or part.startswith("-") for part in pair):
                return None
            transition = (pair[0], pair[1])
            index += 2
        elif name in WRITE_VALUE_FLAGS:
            slot = "--root" if name == "--repo" else name
            if slot in values:
                return None
            if has_inline:
                values[slot] = inline
            else:
                index += 1
                if index >= len(argv) or argv[index].startswith("-"):
                    return None
                values[slot] = argv[index]
        else:
            return None
        index += 1
    if not json_seen or transition is None:
        return None
    return WriteCall(
        transition[0],
        transition[1],
        values.get("--reason", ""),
        values.get("--root", "."),
        dry_run,
        values["--task-id"] if "--task-id" in values else os.environ.get("SWARM_TASK_ID") or None,
        values["--correlation-id"] if "--correlation-id" in values else os.environ.get("SWARM_CORRELATION_ID") or None,
    )


def rust_serves_write(argv: list[str]) -> bool:
    """True exactly for the argv `parse_write_argv` accepts: the `--transition` grammar the gsd_engine binary serves."""
    return parse_write_argv(argv) is not None


class IngestCall(NamedTuple):
    """A served `--ingest`: the path as written, whether `--advisory` was set, and the ids the flags named (env is the binary's)."""

    path: str
    advisory: bool
    root: str
    task_id: str | None
    correlation_id: str | None

    @property
    def target(self) -> str:
        return self.task_id or "<task>"

    @property
    def dry_run(self) -> bool:
        return False


def parse_ingest_argv(argv: list[str]) -> IngestCall | None:
    """The call `argv` makes when it is exactly the `--ingest` grammar the gsd_engine binary serves, else None.

    `--ingest PATH` and `--json` are required. `--advisory`, `--root`/`--repo`, `--task-id` and `--correlation-id` are optional,
    each at most once. A value in its own element that starts with `-`, a repeated value flag, `--dry-run`, `--transition`,
    `--history`, `--reason` and anything else are outside the grammar, matching `parse_ingest_args`."""
    values: dict[str, str] = {}
    json_seen = advisory = False
    index = 0
    while index < len(argv):
        head, equals, inline = argv[index].partition("=")
        if head in ("--json", "--advisory"):
            if equals:
                return None
            if head == "--json":
                json_seen = True
            else:
                advisory = True
        elif head in ("--ingest", "--root", "--repo", "--task-id", "--correlation-id"):
            if equals:
                value = inline
            elif index + 1 >= len(argv) or not argv[index + 1] or argv[index + 1].startswith("-"):
                return None
            else:
                index += 1
                value = argv[index]
            slot = "--root" if head == "--repo" else head
            if not value or slot in values:
                return None
            values[slot] = value
        else:
            return None
        index += 1
    if not json_seen or "--ingest" not in values:
        return None
    return IngestCall(values["--ingest"], advisory, values.get("--root", "."), values.get("--task-id"), values.get("--correlation-id"))


def rust_serves_ingest(argv: list[str]) -> bool:
    """True exactly for the argv `parse_ingest_argv` accepts: the `--ingest` grammar the gsd_engine binary serves."""
    return parse_ingest_argv(argv) is not None


def _ingest_events(path: str) -> list[tuple[str, dict[str, Any], str | None]] | None:
    """The `effects` of an ingest manifest, or None when the file is missing or not that shape."""
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or not isinstance(body.get("effects"), list):
        return None
    events = []
    for item in body["effects"]:
        if not (
            isinstance(item, dict)
            and isinstance(item.get("type"), str)
            and item["type"]
            and isinstance(item.get("payload"), dict)
            and isinstance(item.get("task_id"), (str, type(None)))
        ):
            return None
        events.append((item["type"], item["payload"], item.get("task_id")))
    return events


def _emit_ingest_events(call: IngestCall | None, events: list[tuple[str, dict[str, Any], str | None]]) -> None:
    ctx = Ctx(
        "A01",
        "orch_status",
        call.task_id if call is not None else None,
        call.correlation_id if call is not None else None,
        False,
        Path(call.root).resolve() if call is not None else Path.cwd(),
    )
    for event_type, payload, task_id in events:
        ctx.emit(event_type, payload, task_id=task_id)


def _ingest_on_final(call: IngestCall | None, effects_path: str) -> None:
    """Emits the events of a refused ingest. A missing manifest is a lost event; the refusal itself still stands."""
    events = _ingest_events(effects_path)
    if events is None:
        return
    try:
        _emit_ingest_events(call, events)
    except Exception as exc:  # noqa: BLE001 - the refusal is the answer; say the event was lost
        engine_select.warn(SELECTOR, f"events of a refused ingest were lost ({type(exc).__name__})")


def _ingest_commit(
    call: IngestCall | None, _before: str | None, effects_path: str, reply: dict[str, Any], stdout: bytes
) -> tuple[dict[str, Any], bytes]:
    """Replays a committed ingest: its events, the inline transition, then one live refresh when the manifest asks for it."""
    if call is None:
        return reply, stdout
    try:
        body = json.loads(Path(effects_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _record_effects_lost(call, "effects manifest missing or unparsable")  # type: ignore[arg-type]
        return reply, stdout
    events = _ingest_events(effects_path)
    inline = body.get("inline") if isinstance(body, dict) else None
    if (
        events is None
        or not isinstance(inline, dict)
        or not isinstance(inline.get("task_id"), str)
        or not isinstance(inline.get("from"), str)
    ):
        _record_effects_lost(call, "effects manifest missing or unparsable")  # type: ignore[arg-type]
        return reply, stdout
    try:
        _emit_ingest_events(call, events)
        ctx = Ctx("A01", "orch_status", call.task_id, call.correlation_id, False, Path(call.root).resolve())
        store = TaskStore(root=ctx.root)
        task = store.get(inline["task_id"])
        emit_inline_transition(
            store, task, inline["from"], task["state"], reason=str(inline.get("reason") or f"ingest {Path(call.path).name}"), root=ctx.root
        )
        if body.get("live_refresh") is True:
            from swarm import telemetry  # lazy, as TaskStore._notify_committed does

            telemetry.refresh_live(db_path=store.path, conn=store.conn)
    except Exception as exc:  # noqa: BLE001 - the ingest is committed: say what was lost, never run it again
        _record_effects_lost(call, f"replay failed: {type(exc).__name__}")  # type: ignore[arg-type]
    return reply, stdout


def _binary_env(route: str) -> dict[str, str]:
    """The environment of the gsd_engine process for `route` (a key of ROUTE_KEY_ENV): exactly the names of BINARY_ENV_NAMES and of
    ROUTE_KEY_ENV[route] that are set, nothing else. A name nobody listed is never handed on, so a new variable, a prefix or a
    secret stored under another name cannot reach the binary by accident. An unknown route is a KeyError, never a silent no-key run."""
    names = BINARY_ENV_NAMES | ROUTE_KEY_ENV[route]
    return {key: value for key, value in os.environ.items() if key in names}


class Manifest(NamedTuple):
    """The effects manifest a binary writes after its COMMIT, checked: the run events and the post-commit steps of one transition."""

    effects: tuple[tuple[str, dict[str, Any], str | None], ...]
    inline_from: str
    inline_reason: str
    loop_transitions: tuple[tuple[str, str, str | None], ...] = ()


def _read_manifest(path: str, target: str) -> Manifest | None:
    """The manifest at `path`, or None when it is missing, empty, not JSON or not of the shape of Design 8: `effects` entries with a
    type, a payload object and a task_id or null; `post` with each of live_refresh, lease_settle and inline_transition once, the
    last two naming `target`. A step the Python path always runs and the manifest omits is a broken manifest, not a smaller one."""
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or not isinstance(body.get("effects"), list) or not isinstance(body.get("post"), list):
        return None
    if not isinstance(body.get("loop_transitions"), list):
        return None
    loop_transitions = []
    for item in body["loop_transitions"]:
        if not (
            isinstance(item, dict)
            and item.get("task_id") == target
            and isinstance(item.get("from"), str)
            and isinstance(item.get("to"), str)
            and isinstance(item.get("correlation_id"), (str, type(None)))
        ):
            return None
        loop_transitions.append((item["from"], item["to"], item["correlation_id"]))
    effects = []
    for item in body["effects"]:
        if not (
            isinstance(item, dict)
            and isinstance(item.get("type"), str)
            and item["type"]
            and isinstance(item.get("payload"), dict)
            and isinstance(item.get("task_id"), (str, type(None)))
        ):
            return None
        effects.append((item["type"], item["payload"], item.get("task_id")))
    post: dict[str, dict[str, Any]] = {}
    for item in body["post"]:
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind not in POST_KINDS or kind in post:
            return None
        post[kind] = item
    if set(post) != POST_KINDS or post["lease_settle"].get("task_id") != target or post["inline_transition"].get("task_id") != target:
        return None
    inline = post["inline_transition"]
    if not isinstance(inline.get("from"), str) or not isinstance(inline.get("reason"), str):
        return None
    return Manifest(tuple(effects), inline["from"], inline["reason"], tuple(loop_transitions))


def _state_before(call: WriteCall) -> str | None:
    """The state of the task before the call, as the Python path reads it first (`store.get(tid)["state"]`), or None when there is no
    readable row. A read-only connection, so the selector creates and migrates nothing: the binary checks the schema itself."""
    try:
        db = (swarm_dir(Path(call.root).resolve()) / "tasks.db").resolve()
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            row = conn.execute("SELECT state FROM tasks WHERE task_id=?", (call.target,)).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return None
    return row[0] if row is not None and isinstance(row[0], str) else None


def _call_ctx(call: WriteCall) -> Ctx:
    return Ctx("A01", "orch_status", call.task_id, call.correlation_id, call.dry_run, Path(call.root).resolve())


def _replay(call: WriteCall, manifest: Manifest, before: str | None) -> dict[str, Any]:
    """Runs the effects of a transition the binary committed, in the order of the Python path: the live.json refresh that
    TaskStore's observer makes inside `transition`, then `finish_transition` (lease settlement, inline run events, the manifest's
    events). `before` is the state read before the binary started; the manifest's own `from` stands in when none could be read.
    Returns the task row after the lease settlement, the row Python's own answer carries."""
    ctx = _call_ctx(call)
    store = TaskStore(root=ctx.root)
    try:
        try:
            from swarm import telemetry  # lazy, as TaskStore._notify_committed does

            telemetry.refresh_live(db_path=store.path)
        except Exception:  # noqa: BLE001 - the observer never fails a committed transition
            logging.getLogger("swarm.telemetry").warning("live.json refresh failed", exc_info=True)
        if manifest.loop_transitions:
            # The F1 loop-contract records Python's _apply emits inside the store call, before
            # finish_transition's own events; the refresh above writes no run-log record, so
            # replaying them here keeps the run log in Python's order.
            from swarm import loop_contract
            from swarm.taskstore import TaskState, transition_guards

            for from_state, to_state, correlation_id in manifest.loop_transitions:
                loop_contract.emit_transition(
                    table="swarm.taskstore", entity_kind="task", entity_id=call.target,
                    frm=from_state, to=to_state, correlation_id=correlation_id,
                    guards=transition_guards(TaskState(to_state)), state_dir=store.path.parent)
        return finish_transition(
            store,
            ctx,
            call.target,
            before=manifest.inline_from if before is None else before,
            reason=manifest.inline_reason,
            events=lambda _row: list(manifest.effects),
        )
    finally:
        store.conn.close()


def _run_effects(call: WriteCall | None, before: str | None, effects_path: str) -> tuple[str | None, dict[str, Any] | None]:
    """Runs the effects of a committed write from the manifest at `effects_path`. Returns why they were not all run (else None) and
    the task row after the lease settlement (None when no replay ran to its end).
    A dry run has none; an argv outside the write grammar has no task to replay them for."""
    if call is None:
        return "argv outside the write grammar", None
    if call.dry_run:
        return None, None
    manifest = _read_manifest(effects_path, call.target)
    if manifest is None:
        return "effects manifest missing or unparsable", None
    try:
        return None, _replay(call, manifest, before)
    except Exception as exc:  # noqa: BLE001 - the transition is committed: say what was lost, never run it again
        return f"replay failed: {type(exc).__name__}", None


def _unknown_hint(call: WriteCall | None) -> tuple[str, dict[str, Any]]:
    """The words and details orch_status adds to the unknown-outcome refusal of a write: the history command that tells whether the transition
    committed, and the task the refusal is about (none when the argv is outside the write grammar)."""
    target = call.target if call is not None else "<task>"
    return f"Run `orch_status.py --history {shlex.quote(target)}` before retrying", ({"task_id": target} if call is not None else {})


def _record_effects_lost(call: WriteCall | None, why: str) -> None:
    """Writes the run-log event `orch_status.effects_lost` for a transition that committed but whose effects were not all run."""
    try:
        ctx = _call_ctx(call) if call is not None else Ctx("A01", "orch_status", None, None, False, Path.cwd())
        ctx.emit("orch_status.effects_lost", {"task_id": call.target if call is not None else None, "reason": why})
    except Exception as exc:  # noqa: BLE001 - nothing more can be done for a lost event than to say so
        engine_select.warn(
            SELECTOR, f"effects of a committed transition were lost: {why}; the event could not be recorded ({type(exc).__name__})"
        )


def _settled_reply(reply: dict[str, Any], stdout: bytes, row: dict[str, Any] | None) -> tuple[dict[str, Any], bytes]:
    """The reply to record and the bytes to print once the lease settlement has run. Python answers with the row it read after
    `settle_mirrored` (its `task.notes` and `notes_json.lease` say released, completed or unsettled), while the binary answered with
    the row it committed, before. When `row` (what `_replay` read) differs from the reply's `task`, that `task` is replaced in place,
    so the reply keeps the key order the binary printed, and the bytes are rendered as `AgentScript._print` renders `--json`. When
    the rows are equal, or there is no row (a dry run, a lost manifest, a failed replay) or no `task` object, the binary's `stdout`
    is returned untouched."""
    if row is None or not isinstance(reply.get("task"), dict):
        return reply, stdout
    settled = json.loads(json.dumps(row, default=str))  # the row as the reply carries it: JSON values, as `_print` would write them
    if settled == reply["task"]:
        return reply, stdout
    reply["task"] = settled
    return reply, (json.dumps(reply, indent=2, default=str) + "\n").encode("utf-8")


def _commit_effects(
    call: WriteCall | None, before: str | None, effects_path: str, reply: dict[str, Any], stdout: bytes
) -> tuple[dict[str, Any], bytes]:
    """The `commit` hook of the transition route, run once the binary has committed: the effects of the Python path in its order, the
    run-log event `orch_status.effects_lost` when they were not all run (the answer is still the binary's and nothing is run again), and
    the reply with the task row after the lease settlement."""
    lost, row = _run_effects(call, before, effects_path)
    if lost is not None:
        _record_effects_lost(call, lost)
    return _settled_reply(reply, stdout, row)


# The transition route. A hook that reads a name of this module at call time (a default row, the child guard, rust_serves) is a lambda,
# so a name patched on the module is the one used. Only a real transition to APPROVED verifies signatures: a dry run and every other
# target get no key variable, and only the APPROVED child, which holds the keys, is started with core dumps off (a preexec_fn that
# fails is a start that did not happen).
WRITE_ROUTE = engine_select.Route(
    claims=lambda argv: any(token == "--transition" or token.startswith("--transition=") for token in argv),
    parse=parse_write_argv,
    default=lambda: DEFAULT_ENGINE_WRITE,
    env_route=lambda argv, call: (
        "transition-approved" if call is not None and call.state == "APPROVED" and not call.dry_run else "transition"
    ),
    write=engine_select.WriteFlow(
        before=lambda call: _state_before(call) if call is not None and not call.dry_run else None,
        commit=_commit_effects,
        unknown=_unknown_hint,
        preexec=lambda route: _no_core_dumps if route == "transition-approved" else None,
    ),
)
INGEST_ROUTE = engine_select.Route(
    claims=lambda argv: any(token == "--ingest" or token.startswith("--ingest=") for token in argv),
    parse=parse_ingest_argv,
    default=lambda: DEFAULT_ENGINE_INGEST,
    env_route=lambda argv, call: "ingest",
    write=engine_select.WriteFlow(
        before=lambda call: None,
        commit=_ingest_commit,
        unknown=_unknown_hint,
        preexec=lambda route: _no_core_dumps,
        on_final=_ingest_on_final,
    ),
)
READ_ROUTE = engine_select.Route(
    claims=lambda argv: True,
    parse=lambda argv: argv if rust_serves(argv) else None,
    default=lambda: DEFAULT_ENGINE,
    env_route=lambda argv, call: "history" if any(token == "--history" or token.startswith("--history=") for token in argv) else "list",
)
SELECTOR = engine_select.Selector(SCRIPT, (WRITE_ROUTE, INGEST_ROUTE, READ_ROUTE), RUST_ENV_KEYS, _binary_env)
run_rust = functools.partial(engine_select.run_read, SELECTOR, READ_ROUTE)
run_rust_write = functools.partial(engine_select.run_write, SELECTOR, WRITE_ROUTE)


def select_engine(argv: list[str]) -> int | None:
    """Resolves the engine for one call. An int is the final exit code (the selector already printed the answer); None runs the Python body."""
    return engine_select.select_engine(SELECTOR, argv, release_binary=RELEASE_BINARY)


if __name__ == "__main__":
    answer = select_engine(sys.argv[1:])
    sys.exit(answer if answer is not None else SCRIPT.main())
