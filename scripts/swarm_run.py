#!/usr/bin/env python3
"""A01 — autonomous swarm runner: executes a planned task DAG with headless agent sessions.

Each ready task is dispatched to its agent as a headless session, run with the task.assign prompt on stdin:
    claude -p --agent <slug> --output-format json --permission-mode <mode> …
        [--mcp-config <repo>/.mcp.json --strict-mcp-config] --allowedTools … [mcp__substrate]   (--runtime claude)
    omp -p --mode json --no-title -e <agent-swarm>/omp --cwd <repo>
        --approval-mode write --tools <frontmatter tools>,yield
        --append-system-prompt $SWARM_DIR/agents/<slug>.md --max-time <n>s                   (--runtime omp)
--runtime auto picks grok when SWARM_RUNTIME=grok or grok is on PATH and claude is not, else claude; it never
picks omp (use --runtime omp or SWARM_RUNTIME=omp). Preflight checks only the selected runtime's binary (and
`claude auth status` for claude). The omp result is the `yield` payload of the terminal agent_end, falling back
to the last fenced json block in the final assistant text.
    grok --prompt-file $SWARM_DIR/prompts/<slug>-<id>.md --agent <slug> --output-format json
        --permission-mode <mode> --max-turns <n> --add-dir <agent-swarm> --add-dir <repo>   (--runtime grok)
Grok reads the assignment from a bridge-owned 0600 file (its single-prompt interface takes no stdin); the file is
removed when the session ends. No runtime is launched with permission bypasses; OMP keeps extension discovery and
its explicit guard.

Agent sessions run without signing keys (SWARM_AGENT_SESSION=1, SWARM_CHILD=1, SWARM_AGENT=<slug>); OMP receives
only bounded deny-path guard metadata, never loading references. A gate script they run records nothing.
For each gate task the runner itself runs the gate script on the gate task's own id after the session, while the task is
still leased; the script records signed verdicts, which are applied between rounds by the Task Store.
With SUBSTRATE_URL set (never on --dry-run) each task is worked under a substrate lease the runner holds for its agent:
claimed before dispatch (a denied claim waits), beaten every TTL/3 while the session runs and through review, completed at
DONE, released and re-claimed on CHANGES_REQUESTED, released otherwise; work left in review by an earlier run is claimed
again at start (swarm/substrate_lease.py, docs/substrate-leases.md).
Each boundary that changes the accountable agent (a dependency owned by another agent, a failing gate, an escalation) is
written as a `coord_handoff` packet by its sender, and each assignment carries the task's context rebuilt from the
ledger (swarm/substrate_handoff.py, docs/substrate-handoffs.md).
Each session, each of its lease calls and each packet it sends carries the agent's own SUBSTRATE_TOKEN, from that agent's
env file for the workspace (<repo>); no other SUBSTRATE_TOKEN* reaches the session. The bracketed flags appear when the
install wired the substrate MCP entry into <repo> (swarm/workspace.py, docs/substrate-workspace.md).

  python3 scripts/swarm_run.py                          # run latest plan to completion
  python3 scripts/swarm_run.py --runtime omp            # run it on omp (needs only `omp` on PATH)
  python3 scripts/swarm_run.py --dry-run                # canned agent results; prints each task's invocation to stderr
  python3 scripts/swarm_run.py --once --max-parallel 4  # a single scheduling round
  python3 scripts/swarm_run.py --swarm-timeout 3600     # cancel the whole run after an hour (like a signal)

Scheduling (DESIGN v2.2 D5): a persistent pool of daemon worker threads is refilled the moment a session finishes (reconcile +
dispatchable + select_batch run after every completion, so one slow task never holds back newly ready work). Order is
priority (P0 first), DAG depth, creation time. The global cap is --max-parallel (default SWARM_MAX_PARALLEL, else 4; at
most SWARM_MAX_PARALLEL_CEILING, 32); each agent's manifest max_parallel still applies, and notes.claims keep
overlapping tasks apart. A provider rate limit halves the effective parallelism once per burst (AIMD, swarm.degraded;
swarm.degraded is cleared when it recovers) and a success adds one back after SWARM_RATE_COOLDOWN_S; a transient failure
waits swarm.retry.backoff_s (notes.retry_after). An isolated failure never lowers the parallelism (the task follows the
retry/escalation ladder); SWARM_FAIL_STREAK (default 3, 0 disables) is the circuit for systemic trouble: that many
consecutive non-rate-limit failures of distinct tasks with no success in between halve the effective parallelism once
per streak through the same AIMD limiter (swarm.degraded reason consecutive_failures; a success resets the streak and
recovers the cap additively).
SWARM_SCHEDULER=rounds restores the old per-round barrier as a fallback. One swarm.telemetry.Telemetry per run writes
swarm.run.* events and .swarm/live.json; a monitor thread beats every SWARM_HEARTBEAT_S and flags a silent omp stream
after SWARM_STALL_AFTER_S. SIGINT/SIGTERM/SIGHUP or --swarm-timeout write <swarm_dir>/cancel/<correlation_id>
({requested_wall, reason, grace_s}), wait up to SWARM_CANCEL_GRACE_S (10) for the sessions to leave, then kill their
process groups. The whole shutdown fits in SWARM_SHUTDOWN_BUDGET_S (default 15, the supervisor's SIGTERM -> SIGKILL
window; hooks/autonomous_run.py exports its grace there): the cooperative wait is shortened so that the kill starts
KILL_GRACE_S + KILL_SETTLE_S before the budget ends. A worker exception fails that one task (E-INTERNAL), never its
siblings.
"""

from __future__ import annotations
import codecs
import queue
import hashlib
import importlib
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, wait as futures_wait
from contextlib import contextmanager, nullcontext
from itertools import chain, count
from pathlib import Path
from typing import Any, Callable, NamedTuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from swarm.atomic_file import write_text_atomic  # noqa: E402
from swarm.observability import emit_gsd_omp, stream_subagent_status  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402
from swarm.taskstore import LEGAL_TRANSITIONS, OWNERSHIP_GENERATION_ENV, TaskStore, TaskState as S  # noqa: E402
from swarm.manifest import get_agent, by_capability  # noqa: E402
from swarm.blast_radius import join_result_text, lane_section, prepare_slice_worktree, take_agent_slot  # noqa: E402
from swarm.envelope import build_envelope, sign_envelope  # noqa: E402
from swarm.paths import swarm_dir, latest_correlation, logging_paths  # noqa: E402
from swarm import loop_guard, tool_usage  # noqa: E402
from swarm.continuum import kernel  # noqa: E402
from swarm import scheduler_delegate  # noqa: E402
from swarm.dataplane import hooks as dataplane  # noqa: E402
from swarm.dataplane import runner as dataplane_runner  # noqa: E402
from swarm.dataplane.config import controller_secret, settings as dataplane_settings  # noqa: E402
from swarm.dataplane.hedge import adopt_branch  # noqa: E402
from swarm.dataplane.schema import record_state as dataplane_record_state  # noqa: E402
from swarm.runlog import log_phase  # noqa: E402  # logger unit: phases
from swarm.errors import SwarmError, ErrorCode, ErrorHandler  # noqa: E402
from swarm.gates import SEVERITIES  # noqa: E402
from swarm.verdicts import GATE_SCRIPTS, simulated_failures  # noqa: E402
from swarm.results import (parse_result, validate_result, apply_result, reconcile, reject,  # noqa: E402
                           agent_failed, agent_findings, agent_verdict, UsageProbe)
from swarm import memory as swarm_memory, nested_graphs, realm, substrate_client, substrate_handoff, substrate_lease, substrate_tee, workspace  # noqa: E402
from swarm.claims import ClaimStore, make_claim_table, parse_claims  # noqa: E402
from swarm.hook_trigger import CONTROL_SECRET_ENV  # noqa: E402
from swarm.lifecycle import RunEvent  # noqa: E402
from swarm.limiter import AimdLimiter, detect_rate_limit, env_seconds  # noqa: E402
from swarm.retry import backoff_s, is_transient  # noqa: E402
from swarm.subagent_lifecycle import get_manager, resolve_max_parallel  # noqa: E402
from swarm.telemetry import Telemetry, heartbeat_default  # noqa: E402
from swarm.redact import redact_text  # noqa: E402
from swarm.tools.shared_runtime import cancel_flag_path  # noqa: E402  # one path rule for the writer here and the reader tool

# WR-12: agent sessions are untrusted principals. They get no key material and no SWARM_REQUIRE_KEY: they record
# nothing, so a key-less gate-script preview signs with the dev key instead of exiting 2. The runner keeps all
# three; it performs every APPROVED transition and the recorded gate run.
# SWARM_TASK_ID and SWARM_CORRELATION_ID are the runner's own defaults for script flags. A child that
# inherits them binds its gate scripts to the parent's task (T-06-19).
AGENT_SESSION_STRIPPED = (
    "SWARM_SIGNING_KEY",
    "SWARM_ED25519_KEY",
    "SWARM_ED25519_KEY_FILE",
    "SWARM_REQUIRE_KEY",
    "SWARM_ALLOW_INSECURE_DEV_KEY",
    "SWARM_ATTESTATION_MINT_TOKEN",
    "SWARM_TASK_ID",
    "SWARM_CORRELATION_ID",
    "SWARM_OWNERSHIP_GENERATION",
)
_MISSING_OWNERSHIP = object()


def _open_store(path, args) -> TaskStore:
    """A TaskStore for a worker path: bound to the runner's generation when one is on `args`,
    else opened with the TaskStore default (including the ownership env binding)."""
    generation = getattr(args, "_ownership_generation", _MISSING_OWNERSHIP)
    return TaskStore(path) if generation is _MISSING_OWNERSHIP else TaskStore(path, ownership_generation=generation)

# Deny-only guard policy, never a signer loading reference. Keep the bounds aligned
# with the OMP extension parser; rejecting overflow avoids silently losing a denial.
SIGNER_DENY_PATHS = "SWARM_SIGNER_DENY_PATHS"
SIGNER_DENY_MAX_PATHS = 32
SIGNER_DENY_MAX_PATH_LENGTH = 4096
SIGNER_DENY_MAX_JSON_LENGTH = 131072


def signer_deny_metadata(controller_env: dict[str, str]) -> str | None:
    """Capture configured/private-source denials before removing loadable references.

    Paths are lexical and relative to the controller's actual cwd, just like the
    signer. Do not expand home/env syntax, resolve symlinks, or inspect any file.
    """

    def invalid():
        raise SwarmError(ErrorCode.E_INPUT, "invalid or oversized signer deny-path policy")

    prior = controller_env.get(SIGNER_DENY_PATHS)
    paths = []
    if prior is not None:
        if len(prior) > SIGNER_DENY_MAX_JSON_LENGTH:
            invalid()
        try:
            paths = json.loads(prior)
        except (ValueError, RecursionError):
            invalid()
        if not isinstance(paths, list) or len(paths) > SIGNER_DENY_MAX_PATHS:
            invalid()
        if any(
            not isinstance(path, str)
            or not path.startswith("/")
            or "\0" in path
            or len(path.encode("utf-8", errors="surrogatepass")) > SIGNER_DENY_MAX_PATH_LENGTH
            for path in paths
        ):
            invalid()
    reference = controller_env.get("SWARM_ED25519_KEY_FILE")
    if reference:
        if "\0" in reference:
            invalid()
        paths = [os.path.abspath(reference), *paths]
    # Python preserves exactly two leading slashes; OMP's POSIX normalizer does not.
    paths = list(dict.fromkeys("/" + os.path.normpath(path).lstrip("/") for path in paths))
    if len(paths) > SIGNER_DENY_MAX_PATHS or any(
        len(path.encode("utf-8", errors="surrogatepass")) > SIGNER_DENY_MAX_PATH_LENGTH for path in paths
    ):
        invalid()
    if not paths:
        return None
    encoded = json.dumps(paths, separators=(",", ":"))
    if len(encoded) > SIGNER_DENY_MAX_JSON_LENGTH:
        invalid()
    return encoded


def upstream_context(store: TaskStore, task: dict) -> str:
    def block(dep: str) -> str:
        d = store.get(dep)
        outs = "\n".join(f"  - {o['kind']}: {o['uri']} (v{o['version']})" for o in d["outputs"]) or "  - (no registered artifacts)"
        result = d["notes_json"].get("result") or {}
        return (
            f"### {dep} — {d['title']} ({d['agent_id']}, {d['state']})\n{outs}\n"
            + (f"summary: {result.get('summary_md', '')[:1200]}" if result else "")
        )

    return "\n".join([block(dep) for dep in task["depends_on"]]) or "(no upstream tasks)"


HANDOVER_DEP_CHARS = 1200  # per dependency: the same budget as the upstream summary above
HANDOVER_TOTAL_CHARS = 4000
HANDOVER_LIST_MAX = 5


def _handover_block(dep: str, doc: dict) -> str:
    """One dependency's latest handover as a compact block: goal, what is left, the open points, artifacts, verdict."""

    def clip(value, n: int = 200) -> str:
        text = " ".join(str(value).split())
        return text if len(text) <= n else text[: n - 1] + "…"

    lines = [f"### {dep} ({doc.get('from_agent') or '?'} → {doc.get('to_agent') or '?'})", f"goal: {clip(doc.get('goal'))}"]
    def section(key: str) -> list[str]:
        items = [clip(i, 160) for i in (doc.get(key) or []) if i][:HANDOVER_LIST_MAX]
        return [f"{key.replace('_', ' ')}:", *(f"- {i}" for i in items)] if items else []

    lines += [line for key in ("remaining", "blockers", "open_questions", "constraints") for line in section(key)]
    artifacts = [a for a in (doc.get("artifacts") or []) if isinstance(a, dict)][:HANDOVER_LIST_MAX]
    if artifacts:
        lines += [
            "artifacts:",
            *(f"- {clip(a.get('kind'), 40)}: {clip(a.get('uri'), 120)} {clip(a.get('digest'), 24)}".rstrip() for a in artifacts),
        ]
    verification = doc.get("verification")
    if isinstance(verification, dict):
        lines.append(f"verification: {clip(verification.get('status'), 20)} (confidence {verification.get('confidence')})")
    block = "\n".join(lines)
    return block if len(block) <= HANDOVER_DEP_CHARS else block[: HANDOVER_DEP_CHARS - 1] + "…"


def handover_section(task: dict, repo: Path) -> str:
    """The `## Handover` section of an assignment: for each dependency with a valid latest handover
    (swarm.handover, schema swarm.handover.v1) a compact block. '' when the module is not there, or no dependency has a
    usable handover (missing, malformed or stale ones are skipped: a handover is context, never a gate on dispatch).
    Bounded: HANDOVER_DEP_CHARS per dependency, HANDOVER_TOTAL_CHARS overall."""
    try:
        handover = importlib.import_module("swarm.handover")  # written by the handover unit: absent means nothing to add
    except ImportError as exc:
        if exc.name != "swarm.handover":  # the module is there, but one of its own imports is missing: a fault, not absence
            raise
        return ""
    inspect_fn = getattr(handover, "inspect_handover", None)
    if inspect_fn is None:
        return ""
    receiver = task.get("agent_id")

    def usable_block(dep: str) -> str | None:
        try:
            # one inspection decides and supplies the document: the dependency's plan (correlation), staleness and the
            # receiver's own handover first (a task can hand over to several receivers, A15 and A14 of one release), the
            # newest one as context when none is addressed to it: exactly what the shared handover tools would return
            status, doc = inspect_fn(dep, root=repo, to_agent=receiver or None, correlation_id=task.get("correlation_id"))
        except (SwarmError, OSError, ValueError) as exc:
            _LOG.debug("handover of %s skipped (%s: %s)", dep, type(exc).__name__, exc)
            return None
        if (status or {}).get("status") in ("ok", "partial") and isinstance(doc, dict):
            return _handover_block(dep, doc)
        return None

    blocks = [found for dep in task["depends_on"] if (found := usable_block(dep)) is not None]
    if not blocks:
        return ""
    body = "\n".join(blocks)
    return "\n\n## Handover\n" + (body if len(body) <= HANDOVER_TOTAL_CHARS else body[: HANDOVER_TOTAL_CHARS - 1] + "…")


def pstack_bundle_section(task: dict, agent_id: str) -> str:
    """The `## Pstack bundle` section of an assignment: the per-node archetype bundle, narrowed
    by the agent's agents.json capability policy (swarm/pstack_bundles.py). '' when the task
    names no archetype. A refused bundle is reported in the section, never raised: the runner
    stays fail-soft and the refusal is visible to the session."""
    notes = task.get("notes_json") or {}
    archetype = notes.get("pstack_archetype") or notes.get("archetype")
    if not archetype:
        return ""
    try:
        from swarm import pstack_bundles

        bundle = pstack_bundles.select_bundle(str(archetype), agent_id, notes.get("pstack_bundles"))
        return pstack_bundles.render_bundle_section(bundle)
    except SwarmError as exc:
        return f"## Pstack bundle refused\n{exc}\n"


_SUBSTRATE_CONTEXT: dict[tuple[str, str], str] = {}
_SUBSTRATE_CONTEXT_LOCK = threading.Lock()


def substrate_memory_section(repo: Path, correlation_id: str) -> str:
    """The `## Substrate memory` block (A01's run-start context), computed once per run and cached; '' when off or down."""
    if not substrate_client.enabled():
        return ""
    key = (str(repo), correlation_id)
    with _SUBSTRATE_CONTEXT_LOCK:
        if key not in _SUBSTRATE_CONTEXT:
            try:
                graph_id = substrate_tee.lookup_graph_id(correlation_id, root=repo)
                brief = swarm_memory.run_start_context(substrate_tee.repo_slug(repo), graph_id)
            except Exception:  # noqa: BLE001 - fail open: memory context never stops a dispatch
                brief = ""
            _SUBSTRATE_CONTEXT[key] = f"## Substrate memory\n{brief}\n\n" if brief else ""
        return _SUBSTRATE_CONTEXT[key]


_FABRIC_FRONTIER: dict[tuple[str, str], str] = {}
_FABRIC_FRONTIER_LOCK = threading.Lock()


def fabric_frontier_line(repo: Path, correlation_id: str, notes: dict | None = None) -> str:
    """The plan-time fabric frontier line for the assignment's Brief, or '' when none was recorded. Fail-open.

    The record is the plan JSON's ``fabric`` dict (orch_plan's plan-time cross-check); a task's own
    ``notes["fabric"]`` record wins when present. Rendering reuses ``fabric.frontier_line_for`` on the
    recorded payload, so no new frontier check (and no new drift event) happens at dispatch time.
    """
    try:
        recorded = (notes or {}).get("fabric")
        if not isinstance(recorded, dict) or not recorded.get("status"):
            key = (str(repo), correlation_id)
            with _FABRIC_FRONTIER_LOCK:
                if key not in _FABRIC_FRONTIER:
                    line = ""
                    try:
                        plan_file = swarm_dir(repo) / "plans" / f"{correlation_id}.json"
                        data = json.loads(plan_file.read_text(encoding="utf-8"))
                        recorded = data.get("fabric") if isinstance(data, dict) else None
                        if isinstance(recorded, dict) and recorded.get("status"):
                            from swarm import fabric as _fabric

                            line = _fabric.frontier_line_for(recorded)
                    except Exception:  # noqa: BLE001 - a brief line is context, never a gate on dispatch
                        line = ""
                    _FABRIC_FRONTIER[key] = line
                line = _FABRIC_FRONTIER[key]
            return line
        from swarm import fabric as _fabric

        return _fabric.frontier_line_for(recorded)
    except Exception:  # noqa: BLE001 - fail open: the brief stays as it was
        return ""


def recall_section(task: dict, store) -> str:
    """The assignment's `## Recall` block (W7): an advisory pack of prior outcomes for similar nodes fetched via
    swarm.recall.fetch_pack. Records `notes["recall"] = {"present": bool, "items": n}` (fail-open) so the
    with/without-pack delta stays measurable. `""` when the pack is absent - the run is then identical minus pack.
    """
    try:
        from swarm import recall as swarm_recall
    except ImportError:
        return ""
    node_id = task.get("task_id") or ""
    try:
        pack = swarm_recall.fetch_pack(node_id, task.get("capability") or "")
    except Exception:  # noqa: BLE001 - recall is advisory only and never gates dispatch
        pack = {"pack": [], "source": "absent", "node_id": node_id}
    items = pack.get("pack") or []
    set_notes = getattr(store, "set_notes", None)
    if callable(set_notes):
        try:
            set_notes(node_id, recall={"present": bool(items), "items": len(items)})
        except Exception:  # noqa: BLE001 - the measured delta must not stop dispatch
            pass
    return swarm_recall.render_section(pack)


# X2 hindsight write-back: the lane lesson offered once per unit close. Offer logic lives in
# swarm/lane_lessons.py (build_candidate/offer); the X1 memory-function check in
# swarm/store_capabilities.py gates availability when present (else substrate URL presence).
# Either way the close is never gated: memory off/down/unavailable, a dry run, an empty outcome,
# an unimportable sibling and any unexpected error only record a marked state in
# notes["hindsight"] plus a hindsight.offered event.


def _hindsight_note(store, tid: str, record: dict) -> None:
    """Best-effort notes["hindsight"] write: the offer state the handover/result carries. Never raises."""
    try:
        store.set_notes(tid, hindsight=record)
    except Exception:  # noqa: BLE001 - provenance must not gate unit close
        pass


def _hindsight_emit(emit, record: dict) -> None:
    """Best-effort hindsight.offered event. Never raises."""
    try:
        if callable(emit):
            emit("hindsight.offered", record)
    except Exception:  # noqa: BLE001 - telemetry must not gate unit close
        pass


def _hindsight_outcome(task: dict, outcome: str, result: dict | None, tid: str, corr: str) -> dict:
    """The build_candidate outcome: verdict + join keys plus the lesson material.

    A failure offers a retro keyed by the error code (its message rides as the root cause);
    a pass offers a first-pass pattern from the summary head. Capability-keyed fallbacks keep
    a verdict close total: only a missing outcome offers nothing (the caller skips those).
    """
    capability = str(task.get("capability") or task.get("agent_id") or "unit")
    shaped: dict[str, Any] = {
        "verdict": outcome,
        "task_id": tid,
        "correlation_id": corr,
        "graph_id": corr,
        "node_id": tid,
        "agent": str(task.get("agent_id") or capability),
        "attempt": _hindsight_attempt(task),
    }
    failed = outcome == "FAILED" or (isinstance(result, dict) and result.get("state") == "FAILED")
    if failed:
        code, msg = "", ""
        if isinstance(result, dict):
            err = result.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or "")
                msg = str(err.get("message") or "")
            elif err:
                code = str(err)
        detail = re.sub(r"\s+", " ", (code or msg or f"failed:{capability}").strip().lower())
        shaped["failure_mode"] = detail or capability.lower()
        if code and msg and msg != code:
            shaped["root_cause"] = re.sub(r"\s+", " ", msg.strip())[:500]
    else:
        detail = ""
        if isinstance(result, dict):
            detail = re.sub(r"\s+", " ", str(result.get("summary_md") or "").strip())
        shaped["pattern"] = detail or f"first-pass:{capability}"
    return shaped


def _hindsight_attempt(task: dict) -> int:
    """The memory-write attempt: the task attempt, 1 when it is missing or unusable."""
    attempt = task.get("attempt") or 1
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        return 1
    return attempt


def offer_hindsight_at_close(store, task, outcome, *, result=None, emit=None, env=None) -> str:
    """Offer the lane's hindsight lesson once the unit's verdict is final. Returns the offer state.

    Fail-open (X2): memory off/down/unavailable, a dry run, an empty outcome, an unimportable
    sibling and any unexpected error only record a marked state in notes["hindsight"] (the X1
    memory-function mark rides in record["x1"]) plus a hindsight.offered event — the close is
    never gated and this function never raises. Offer logic lives in swarm/lane_lessons.py;
    this hook only delegates (build_candidate → offer) and records the mapped state.
    """
    tid = ""
    record: dict[str, Any] = {"state": "SKIPPED", "reason": "unexpected", "x1": "memory-function:check-pending"}
    try:
        task = task or {}
        tid = str(task.get("task_id") or "")
        corr = str(task.get("correlation_id") or task.get("corr") or "")
        outcome_s = str(outcome or "")
        if isinstance(result, dict) and not outcome_s:
            outcome_s = str(result.get("state") or "")

        def finish(state: str, **kw: Any) -> str:
            record.update({"task_id": tid, "outcome": outcome_s, "state": state, **kw})
            _hindsight_note(store, tid, dict(record))
            _hindsight_emit(emit, dict(record))
            return state

        notes = task.get("notes_json") or {}
        if notes.get("dry_run"):
            return finish("SKIPPED", reason="dry-run", via="none")
        if not tid or not corr:
            return finish("SKIPPED", reason="missing-ids", via="none")
        if not outcome_s and result is None:
            return finish("SKIPPED", reason="empty-outcome", via="none")
        # X1 memory-function gate: the hook owns the skip/mark. A down/degraded
        # map state or a disabled substrate skips without delegating, so no
        # write is ever attempted when memory is known down/off. Unknown map
        # states proceed: the offer itself reports mid-flight failures.
        try:
            _sc = importlib.import_module("swarm.store_capabilities")
            _get = getattr(_sc, "get", None)
            _mem = _get("memory") if callable(_get) else "unknown"
            _map_down = isinstance(_mem, str) and _mem.strip().lower() in ("down", "degraded")
        except Exception:  # noqa: BLE001 - an unreadable gate reads as down, never as open
            _map_down = True
        if _map_down or not substrate_client.enabled(env):
            return finish("UNAVAILABLE", reason="substrate.disabled", via="none", x1="memory-function:unavailable")
        record["x1"] = "memory-function:available"
        # Owned path: shape the close into a candidate and offer it. No offer logic lives here.
        try:
            _ll = importlib.import_module("swarm.lane_lessons")
            _build = getattr(_ll, "build_candidate", None)
            _offer = getattr(_ll, "offer", None)
        except Exception:  # noqa: BLE001 - absent or broken sibling: skip, never gate close
            _ll, _build, _offer = None, None, None
        if not callable(_build) or not callable(_offer):
            return finish("SKIPPED", reason="lane-lessons:unavailable", via="none")
        try:
            candidate = _build(_hindsight_outcome(task, outcome_s, result if isinstance(result, dict) else None, tid, corr))
            if candidate is None:
                return finish("SKIPPED", reason="empty-outcome", via="lane_lessons")
            offered = _offer(candidate)
            state = str(getattr(offered, "state", offered) or "UNAVAILABLE").upper()
            entry = getattr(offered, "entry_id", None)
            extra = {"entry_id": entry} if entry else {}
            return finish(state, reason=str(getattr(offered, "reason", "") or ""), via="lane_lessons", **extra)
        except Exception as exc:  # noqa: BLE001 - an owned-path failure is UNKNOWN, retry-safe by key
            return finish("UNAVAILABLE", reason=f"lane-lessons:{type(exc).__name__}"[:200], via="lane_lessons")
    except Exception:  # noqa: BLE001 - hindsight never breaks unit close
        _hindsight_note(
            store,
            tid,
            {"task_id": tid, "state": "SKIPPED", "reason": "unexpected", "x1": str(record.get("x1") or "memory-function:unknown")},
        )
        _hindsight_emit(emit, {"task_id": tid, "state": "SKIPPED", "reason": "unexpected"})
        return "SKIPPED"


def assignment_prompt(store: TaskStore, task: dict, agent: dict, repo: Path, lease_s: int | None = None, handoffs: str = "") -> str:
    """The session's stdin. `lease_s` is the granted TTL of the task's substrate lease (LEASE-05); a task dispatched
    unleased keeps the old meaning, its wall-clock budget. `handoffs` is the task's context rebuilt from the substrate
    ledger (substrate_handoff.render), after the Task Store's upstream section; '' leaves the prompt as it was."""
    assign = {
        "task_id": task["task_id"],
        "correlation_id": task["correlation_id"],
        "agent_id": agent["id"],
        "capability": task["capability"],
        "title": task["title"],
        "lease_s": lease_s if lease_s is not None else task["budget"].get("max_wall_s", 1800),
        "inputs": task["inputs"],
        "acceptance": task["acceptance"],
        "budget": task["budget"],
        "risk_class": task["risk_class"],
        "priority": task["priority"],
        "attempt": task["attempt"],
        "rework_loop": task["rework_loops"],
    }
    notes = task["notes_json"]
    if notes.get("gate"):
        assign["gate"] = notes["gate"]
        assign["gate_for"] = notes["gate_for"]
    env = sign_envelope(
        build_envelope(
            source="A01@runner",
            target=agent["id"],
            msg_type="task.assign",
            payload=assign,
            correlation_id=task["correlation_id"],
            priority=task["priority"],
            risk_class=task["risk_class"],
        )
    )
    rework = ""
    if task["rework_loops"] and notes.get("feedback"):
        rework = "\n## Rework feedback (CHANGES_REQUESTED)\nAddress every finding below before reporting IN_REVIEW:\n" + json.dumps(
            notes["feedback"], indent=2
        )
    lane_note = lane_section(notes)
    sandbox_note = ""
    _sb_binding = notes.get("sandbox_binding")
    if isinstance(_sb_binding, dict) and _sb_binding.get("sandbox_id"):
        # Realm sandbox lane (W3 contract, E3 spawn wiring): the lane was resolved active at spawn
        # (realm.resolve_spawn_lane, before claim/assignment); this session executes inside the sandbox.
        sandbox_note = (
            f"\n## Realm sandbox lane\nThis task is bound to Realm sandbox `{_sb_binding['sandbox_id']}`"
            f" (project `{_sb_binding.get('project') or ''}`, profile `{_sb_binding.get('profile') or ''}`"
            + (f", Realm session `{_sb_binding['session_id']}`" if _sb_binding.get("session_id") else "")
            + "). The lane is this session's execution path: run every command inside the sandbox via "
            "`swarm.realm.exec_in_sandbox(sandbox_id, argv)` (argv list, never a shell string); do not "
            "run task commands on the host.\n"
        )
    workbook_note = ""
    workbook_ref = notes.get("workbook_ref")
    if workbook_ref:
        from swarm.workbook import render_brief, verify_workbook
        from swarm.manifest import load_manifest

        verified = verify_workbook(workbook_ref)
        if verified is not None:
            # A workbook_ref supersedes the path-list form: the verified steps are the brief.
            workbook_note = (
                "## Workbook steps - work these in order, evidence for every check\n"
                f"{render_brief(verified, load_manifest())}\n"
                'Report each step in your result JSON as "workbook_steps": '
                '[{"step_id": "<id>", "state": "started|check-passed|check-failed|evidence-attached", '
                '"evidence": "..."}]. A check-passed or evidence-attached step must carry evidence, and steps '
                "are sequential: a passing step requires every prior step already passing.\n"
            )
    if not workbook_note:
        workbooks = notes.get("required_workbooks") or []
        if workbooks:
            listed = "\n".join(f"- {path}" for path in workbooks)
            workbook_note = (
                "## Required workbooks - read these before anything else\n"
                "Read every file listed below in full before any other work:\n"
                f"{listed}\n"
                "If any listed file is missing or unreadable, finish FAILED with error code E-DEP, "
                "naming the missing or unreadable path, and do no domain work.\n"
                'Include in your result JSON a "workbook_digests" object mapping each listed absolute path to the '
                "lowercase hex sha256 of that file's bytes, computed after reading it. An IN_REVIEW result without a "
                "matching digest for every listed workbook is refused mechanically.\n"
            )
    gate_note = ""
    if notes.get("gate"):
        gate_note = (
            f"\n## Gate instructions\nYou are issuing the **{notes['gate']}** gate for tasks {notes['gate_for']}. "
            f"Run your gate script with `--task-id {task['task_id']}` (this gate task's own id) to see its findings; "
            f"in this headless session it records nothing. After the session the runner re-runs it with the "
            f"signing key and records the verdict on each gate_for target. Then report one JSON with "
            f'`"gate": "{notes["gate"]}"` and `"verdicts": {{"<target_task_id>": {{"verdict": "pass|fail", "findings": [...]}}}}` '
            f"(advisory: fail findings become rework feedback, review findings are passed to the review gate "
            f"script; only script-written verdicts count)."
        )
    handover_note = handover_section(task, repo)
    bundle_note = pstack_bundle_section(task, agent["id"])
    if bundle_note and workbook_note:
        # precedence: the bundle rides the workbook context instead of a standalone section
        workbook_note += bundle_note
        bundle_note = ""
    recall_note = recall_section(task, store)
    tool_note = ""
    _mode = tool_usage.gate_mode()
    if _mode != "off" and not notes.get("gate"):
        from swarm.tool_registry import iter_entries, load_document

        _doc = load_document()
        tool_note = tool_usage.required_tools_note(
            agent["id"], str(task["capability"]), tool_usage.permitted_tools(_doc, agent["id"]),
            tool_usage.load_policy(), mode=_mode)
        # Caller-first XML migration (PR-3): the assignment also carries the agent's registry
        # tools in the scheme's tagged shape (docs/xml-tag-scheme.md, prompt layer), rendered by
        # the same renderer that writes the agent prompts' <registry_tools> blocks, so a caller
        # sees the tagged form at assignment time while tools still accept both shapes.
        from swarm.tool_xml import render_agent_tools_xml

        _entries = [
            t for _c, t in iter_entries(_doc)
            if isinstance(t, dict) and agent["id"] in (t.get("permitted_callers") or [])
        ]
        if _entries:
            tool_note += "\n" + render_agent_tools_xml(agent["id"], _entries) + "\n"
    fabric_line = fabric_frontier_line(repo, task["correlation_id"], notes)
    fabric_note = f"{fabric_line}\n" if fabric_line else ""
    return (
        substrate_memory_section(repo, task["correlation_id"])
        + f"""# task.assign (signed envelope)
```json
{json.dumps(env, indent=2)}
```

## Brief
{notes.get("brief_excerpt", "")}
{fabric_note}{lane_note}{sandbox_note}{workbook_note}{bundle_note}{recall_note}
## Working repository
{repo}
Swarm runtime lives at {ROOT} (scripts: `python3 {ROOT}/scripts/<script>.py --root {repo} --task-id {task["task_id"]} --correlation-id {task["correlation_id"]} --json`).

## Upstream artifacts
{upstream_context(store, task)}{handoffs}{handover_note}
{gate_note}{rework}{tool_note}

Execute the task per your agent instructions and finish with your summary and the single ```json result block."""
    )


def _witness_engine(engine: str) -> None:
    """Appends the scheduler engine this run used to the file named by SWARM_SCHEDULER_WITNESS, when that is set. The native gate
    (scripts/ci_scheduler_rust.sh) reads that file, so a leg whose children ran on another engine cannot pass unnoticed. Unset: no-op."""
    witness = os.environ.get("SWARM_SCHEDULER_WITNESS")
    if witness:
        with open(witness, "a", encoding="utf-8") as handle:
            handle.write(engine + "\n")


def preflight_signing() -> None:
    """Refuse before any task is claimed when task.assign cannot be signed.

    Same messages as sign_envelope. A REQUIRE_KEY or unloadable-Ed25519 misconfiguration
    is reported first; otherwise a keyless run raises ``fail-closed: no signing key configured``.
    ``--dry-run`` signs task.assign too, so it takes the same check. Nothing here claims a task.
    """
    from swarm.envelope import validate_signing_key, insecure_dev_key, real_key_configured

    err = validate_signing_key()
    if err:
        raise SwarmError(ErrorCode.E_POLICY, err)
    if not real_key_configured() and insecure_dev_key() is None:
        raise SwarmError(
            ErrorCode.E_POLICY,
            "fail-closed: no signing key configured — task transitions and gate verdicts are signed, so a run"
            " cannot start without one. Set SWARM_ED25519_KEY to a 64-hex Ed25519 seed (or SWARM_SIGNING_KEY to"
            " any secret) and re-run; SWARM_ALLOW_INSECURE_DEV_KEY=1 permits an unsigned local dev key (never"
            " combine it with SWARM_REQUIRE_KEY=1).",
        )
    # The runner is the mint owner process for wait-kind proofs:
    # derive the mint token from the configured signing key when the
    # operator did not set SWARM_ATTESTATION_MINT_TOKEN explicitly.
    if not os.environ.get("SWARM_ATTESTATION_MINT_TOKEN"):
        _tok = os.environ.get("SWARM_SIGNING_KEY") or ""
        os.environ["SWARM_ATTESTATION_MINT_TOKEN"] = _tok if len(_tok) >= 16 else "swarm-runner-owner"


def preflight_auth(claude_bin: str) -> None:
    """Fail fast (E-DEP) when the CLI has no credentials instead of burning task attempts."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    try:
        proc = subprocess.run([claude_bin, "auth", "status"], capture_output=True, text=True, timeout=30)
        status = json.loads(proc.stdout or "{}")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as exc:
        # older CLI without `auth status`; let the first task surface any problem
        _LOG.debug("claude auth status unavailable (%s: %s); continuing", type(exc).__name__, exc)
        return
    if status.get("loggedIn") is False:
        raise SwarmError(
            ErrorCode.E_DEP,
            "claude CLI is not logged in — run `claude login` (or `claude setup-token` for headless use) "
            "or export ANTHROPIC_API_KEY; use --dry-run to simulate without credentials",
        )


RUNTIMES = ("claude", "grok", "omp")
CLAUDE_PERMISSION_MODES = ("default", "acceptEdits", "plan")
GROK_PERMISSION_MODES = CLAUDE_PERMISSION_MODES  # grok's --permission-mode accepts these; bypassPermissions stays refused
OMP_APPROVAL_MODES = ("write", "always-ask")
# the child-env deltas every runtime gets; --dry-run prints exactly these (never key material)
CHILD_ENV_KEYS = ("SWARM_DIR", "SWARM_CHILD", "SWARM_AGENT_SESSION", "SWARM_AGENT", "AIO_UPLIFT", "AIO_SWARM")
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?", re.S)
FRONTMATTER_TOOLS = re.compile(r"^tools:[ \t]*(.*?)[ \t]*$", re.M)


def resolve_runtime(explicit: str) -> str:
    """claude|grok|omp as given; auto: SWARM_RUNTIME=grok|omp, else grok when grok is on PATH and claude is not,
    else claude. auto never picks omp from PATH (OPEN-3)."""
    if explicit in RUNTIMES:
        return explicit
    if os.environ.get("SWARM_RUNTIME") in ("grok", "omp"):
        return os.environ["SWARM_RUNTIME"]
    if shutil.which("grok") and not shutil.which("claude"):
        return "grok"
    return "claude"


def runtime_bin(runtime: str, args) -> str:
    return {
        "claude": getattr(args, "claude_bin", "claude"),
        "grok": getattr(args, "grok_bin", "grok"),
        "omp": getattr(args, "omp_bin", "omp"),
    }[runtime]


def unsupported_approval(runtime: str, args) -> tuple[ErrorCode, str] | None:
    """The named refusal for an unsupported transport or bypass mode, as (code, message); None when it may be dispatched."""
    if runtime == "grok" and args.permission_mode not in GROK_PERMISSION_MODES:
        return (ErrorCode.E_INPUT, "grok requires normal permission mode: default, acceptEdits or plan")
    if runtime == "omp" and getattr(args, "approval_mode", "write") not in OMP_APPROVAL_MODES:
        return (ErrorCode.E_INPUT, "omp requires normal approval mode: write or always-ask")
    if runtime == "claude" and args.permission_mode not in CLAUDE_PERMISSION_MODES:
        return (ErrorCode.E_INPUT, "claude requires normal permission mode: default, acceptEdits or plan")
    return None


def validate_runtime_approval(runtime: str, args) -> None:
    """Refuse unsupported transports and bypass modes before a task or lease is claimed."""
    refused = unsupported_approval(runtime, args)
    if refused is not None:
        raise SwarmError(*refused)


def omp_agent(slug: str, sdir: Path) -> tuple[str, Path]:
    """(--tools CSV incl. yield, body file): omp/agents/<slug>.md's frontmatter tools, and its body with the
    frontmatter stripped, written to $SWARM_DIR/agents/<slug>.md (a missing file would be appended as literal text)."""
    src = ROOT / "omp" / "agents" / f"{slug}.md"
    try:
        raw = src.read_text(encoding="utf-8")
    except OSError as e:
        raise SwarmError(ErrorCode.E_DEP, f"omp agent body {src} unreadable ({e.strerror}); run scripts/build_agents.py") from e
    fm = FRONTMATTER.match(raw)
    tools_m = FRONTMATTER_TOOLS.search(fm.group(1)) if fm else None
    if fm is None or tools_m is None:
        raise SwarmError(ErrorCode.E_DEP, f"omp agent body {src} has no frontmatter tools: line")
    tools = [t.strip() for t in tools_m.group(1).strip("\"'").split(",") if t.strip()]
    if "yield" not in tools:
        tools.append("yield")
    body = sdir / "agents" / f"{slug}.md"
    body.parent.mkdir(parents=True, exist_ok=True)
    # atomic: parallel tasks of one agent rewrite the same file while an earlier child may be reading it
    tmp = body.with_name(f".{slug}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(raw[fm.end() :], encoding="utf-8")
        os.replace(tmp, body)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return ",".join(tools), body


def headless_command(
    runtime: str, agent: dict, repo: Path, sdir: Path, args, prompt_file: Path | None = None
) -> tuple[list[str], dict, Path]:
    """(argv, env, cwd) of one agent session; the prompt goes on stdin, or for grok in `prompt_file`. Shared by the
    live path and --dry-run.

    `repo` is the installed workspace (ADR 0001 S4). The child's environment holds no token but its own: every
    SUBSTRATE_TOKEN* the runner has is dropped, and SUBSTRATE_TOKEN is set from the agent's env file, the one the lease
    calls use too (swarm/workspace.py). Each runtime reads the `substrate` MCP entry the install wrote:
    - claude runs in this checkout, where a workspace `.mcp.json` is never read, so it is passed as --mcp-config
      (strict: the agent's tools list admits no other server anyway) and its tools are added to --allowedTools;
    - grok reads the assignment from `prompt_file` (--prompt-file), its MCP entry from the workspace's .grok config;
    - omp reads `.mcp.json` from its --cwd, and its --tools list does not hide MCP tools (they are xd:// devices)."""
    validate_runtime_approval(runtime, args)
    slug = agent["slug"]
    # Child sessions are full CLI sessions: their brief fires UserPromptSubmit. Mark them so
    # Prompt Uplift (20 min/agent) and the swarm kickoff hooks stay off — uplift runs once, on the user's prompt.
    controller_env = dict(os.environ)
    deny_metadata = signer_deny_metadata(controller_env) if runtime == "omp" else None
    env, _source, _problem = workspace.child_env(
        {k: v for k, v in controller_env.items() if k not in AGENT_SESSION_STRIPPED and k not in CONTROL_SECRET_ENV
         and not controller_secret(k) and k != SIGNER_DENY_PATHS}, repo, agent["id"]
    )
    if deny_metadata is not None:
        env[SIGNER_DENY_PATHS] = deny_metadata
    env.pop("SWARM_SUBSTRATE_AGENT", None)  # never inherit another process's MCP authorization marker
    # SWARM_AGENT: the session's agent identity; the omp swarm_gate tool runs only that agent's gate (WR-03)
    env.update(SWARM_DIR=str(sdir), SWARM_CHILD="1", SWARM_AGENT_SESSION="1", SWARM_AGENT=slug, AIO_UPLIFT="0", AIO_SWARM="0")
    model = ["--model", args.model] if args.model else []
    binary = runtime_bin(runtime, args)
    disabled = (env.get("SUBSTRATE_DISABLED") or "").strip() == "1"
    wired = (not disabled) and workspace.projected_mcp(repo, runtime)
    if disabled:
        env.pop(workspace.TOKEN, None)
        env.pop("SUBSTRATE_URL", None)
        env.pop("SWARM_SUBSTRATE_AGENT", None)
    if runtime == "grok":
        # the assignment is read from a file: grok's single-prompt interface does not read this runner's stdin
        # grok works only in its cwd (it refuses --add-dir), so the session runs in the workspace that holds .grok/agents
        prompt_argv = ["--prompt-file", str(prompt_file)] if prompt_file is not None else []
        return (
            [
                binary,
                *prompt_argv,
                "--agent",
                slug,
                "--output-format",
                "json",
                "--permission-mode",
                args.permission_mode,
                "--max-turns",
                str(args.max_turns),
                *model,
            ],
            env,
            repo,
        )
    if runtime == "omp":
        if wired and env.get(workspace.TOKEN):
            env["SWARM_SUBSTRATE_AGENT"] = slug
        tools, body = omp_agent(slug, sdir)
        # omp aborts cleanly before the python timeout: a 10% margin of 5–60 s, never below 1 s (WR-03)
        margin = min(60, max(5, args.task_timeout // 10))
        # -e spelled as omp's absolute root path: omp dedups extension roots by that string, not realpath (D-01)
        return (
            [
                binary,
                "-p",
                "--mode",
                "json",
                "--no-title",
                "-e",
                str((ROOT / "omp").resolve()),
                "--cwd",
                str(repo),
                "--approval-mode",
                getattr(args, "approval_mode", "write"),
                "--tools",
                tools,
                "--append-system-prompt",
                str(body),
                "--max-time",
                f"{max(1, args.task_timeout - margin)}s",
                *model,
            ],
            env,
            repo,
        )
    cmd = [
        binary,
        "-p",
        "--agent",
        slug,
        "--output-format",
        "json",
        "--permission-mode",
        args.permission_mode,
        "--max-turns",
        str(args.max_turns),
        "--add-dir",
        str(ROOT),
        *model,
    ]
    allowed = [t.strip() for t in (args.allowed_tools or "").split(",") if t.strip()]
    if wired:
        cmd += ["--mcp-config", str(workspace.mcp_config(repo, runtime)), "--strict-mcp-config"]
        allowed.append(workspace.CLAUDE_TOOLS)
    if allowed:
        cmd += ["--allowedTools", *allowed]
    return cmd + ["--add-dir", str(repo)], env, ROOT  # cwd ROOT: .claude/agents resolves


def omp_stream_text(stdout: str) -> tuple[str, dict]:
    """Normalise an `omp -p --mode json` stream to (final text, meta). The text is the last assistant message's
    text parts from the last terminal agent_end, plus — when the session yielded successfully — a trailing fenced
    json block of the yield data, so parse_result (last block wins) takes the yield payload first."""
    session_id, turns, end = None, 0, None
    def absorb(line: str) -> None:
        nonlocal session_id, turns, end
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(ev, dict):
            return
        if ev.get("type") == "session":
            session_id = ev.get("id")
        elif ev.get("type") == "turn_end":
            turns += 1
        elif ev.get("type") == "agent_end" and ev.get("isTerminal") is not False:
            end = ev

    kernel.each(absorb, stdout.splitlines())
    meta = {"session_id": session_id, "total_cost_usd": None, "num_turns": turns, "is_error": True}
    if end is None:
        return "", meta
    messages = [m for m in end.get("messages") or [] if isinstance(m, dict)]
    assistants = [m for m in messages if m.get("role") == "assistant"]
    last = assistants[-1] if assistants else {}
    content = last.get("content") or []
    text = (
        content
        if isinstance(content, str)
        else "\n".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") == "text")
    )
    meta["total_cost_usd"] = sum(((m.get("usage") or {}).get("cost") or {}).get("total") or 0 for m in assistants)
    meta["is_error"] = last.get("stopReason") in ("error", "aborted")
    yielded = next((m for m in reversed(messages) if m.get("role") == "toolResult" and m.get("toolName") == "yield"), None)
    if yielded is not None:
        details = yielded.get("details")
        details = details if isinstance(details, dict) else {}
        if yielded.get("isError") is False and details.get("status") == "success":
            if isinstance(details.get("data"), dict):
                text += f"\n```json\n{json.dumps(details['data'])}\n```"
        else:
            # D-02: an error yield fails the session, whatever json block the assistant text carries (WR-02)
            meta["yield_error"] = details.get("error") or f"yield status={details.get('status')} isError={yielded.get('isError')}"
            meta["is_error"] = True
    return text, meta


class AgentTimeout(subprocess.TimeoutExpired):
    """The session outlived --task-timeout and its process group was killed; text/meta hold its partial output."""

    def __init__(self, cmd, timeout, text: str, meta: dict):
        super().__init__(cmd, timeout)
        self.text, self.meta = text, meta


class LeaseStopped(Exception):
    """The lease keeper stopped the dispatch: the substrate says the runner no longer holds the task's node (LEASE-06),
    or the task moved on in another process. `reason` is the FAILED reason from substrate_lease's refusal table (or
    substrate_lease.moved_on_reason); text/meta hold the session's partial output."""

    def __init__(self, reason: str, text: str, meta: dict):
        super().__init__(reason)
        self.reason, self.text, self.meta = reason, text, meta


class DispatchWatch:
    """The lease keeper's handle on one dispatch (LEASE-06), attached before the session spawns and detached once the
    result is applied. `stop(reason)` records the first reason and stops whichever child works the task at that moment:
    the agent session, then the runner's gate script. A child that attaches after a reason was recorded is stopped at
    once, and `applying` refuses the result, so a lost lease never gets a verdict recorded or a result accepted."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reason: str | None = None
        self._child: Callable[[str], None] | None = None

    def stop(self, reason: str) -> None:
        with self._lock:  # waits while a result is being applied: that result was written under a held lease
            if self.reason is None:
                self.reason = reason
            child = self._child
        if child is not None:
            child(self.reason)

    def attach(self, child: Callable[[str], None] | None) -> None:
        """`on_session` / `on_process`: the running child's stop, or None once it has ended."""
        with self._lock:
            self._child = child
            reason = self.reason
        if child is not None and reason is not None:
            child(reason)

    def check(self, text: str, meta: dict) -> None:
        if self.reason is not None:
            raise LeaseStopped(self.reason, text, {**meta, "lease_stopped": self.reason})

    @contextmanager
    def applying(self, text: str, meta: dict):
        """Write the result only while no stop has been recorded, and hold the keeper's stop off until it is written."""
        with self._lock:
            self.check(text, meta)
            yield


# process groups of the running children (agent sessions, the runner's gate scripts): they run in their own session,
# so a signal to the runner's group misses them
_SESSIONS: dict[int, ChildGroup] = {}
_SESSIONS_LOCK = threading.Lock()
_STOPPING = threading.Event()  # the runner is ending its sessions: a session that registers now is killed at once
_FORWARDED = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)  # each one starts a cooperative cancel (see CancelRequest)
STOP_GRACE_S = 10  # a stopped or timed-out child group gets this long between SIGTERM and SIGKILL
SHUTDOWN_REASON = "E-TIMEOUT: runner shutdown"
_stop_reason = SHUTDOWN_REASON  # what a session that registers after kill_sessions began is stopped with


def kill_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass  # the group has already gone
    except PermissionError as exc:
        _LOG.warning("signal %s to process group %s refused: %s", sig, pgid, exc)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _end_group(pgid: int, deadline: float) -> None:
    """Return once no process is left in the group, SIGKILLing what is still there at `deadline` (monotonic). The
    leader's exit proves nothing: a tool with its own pipes can outlive SIGTERM after its parent has gone."""
    def linger(until: float) -> None:
        """Wait until the group is empty or `until` (monotonic) has passed."""

        def poll() -> bool | None:
            if _group_alive(pgid) and time.monotonic() < until:
                time.sleep(0.05)
                return None
            return True

        kernel.unfold(poll)

    linger(deadline)
    if _group_alive(pgid):
        kill_group(pgid, signal.SIGKILL)
        linger(time.monotonic() + 2)  # SIGKILL cannot be caught; what is left is the init process reaping orphans
        if _group_alive(pgid):
            _LOG.error("process group %s still alive after SIGKILL; left running", pgid)


def kill_sessions(grace: float = 5, reason: str = SHUTDOWN_REASON) -> None:
    """SIGTERM every session group, so omp disposes its session and tool processes; SIGKILL what outlives `grace` s
    (WR-09). The workers still reap their sessions and record the killed tasks as rejected results (FAILED with
    `reason`), clearing notes.running, so the next run retries them."""
    global _stop_reason
    with _SESSIONS_LOCK:
        _STOPPING.set()
        _stop_reason = reason
        sessions = list(_SESSIONS.values())
    kernel.each(lambda group: group.stop(reason, grace=grace), sessions)
    groups = [group.pgid for group in sessions]
    deadline = time.monotonic() + grace

    def await_exit() -> bool | None:
        nonlocal groups
        if groups and time.monotonic() < deadline:
            time.sleep(0.1)
            groups = [g for g in groups if _group_alive(g)]
            return None
        return True

    kernel.unfold(await_exit)
    kernel.each(lambda pgid: kill_group(pgid, signal.SIGKILL), groups)


def reap_group(proc: subprocess.Popen) -> tuple[str, str]:
    """SIGTERM the child's whole process group, SIGKILL it after STOP_GRACE_S; the partial (stdout, stderr).
    Waits for the leader, then for the group, bounded by STOP_GRACE_S: members still alive at that bound are SIGKILLed."""
    deadline = time.monotonic() + STOP_GRACE_S
    def signal_and_collect(sig: int) -> tuple[str, str] | None:
        kill_group(proc.pid, sig)
        try:
            out = proc.communicate(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            return None
        _end_group(proc.pid, deadline)
        return out

    collected = kernel.first(signal_and_collect, (signal.SIGTERM, signal.SIGKILL))
    if collected is not None:
        return collected
    proc.kill()  # a descendant that left the group still holds the pipes
    try:
        proc.wait(timeout=KILL_SETTLE_S)
    except subprocess.TimeoutExpired:
        _LOG.error("child pid %s did not exit within %.1fs of SIGKILL; abandoned", proc.pid, KILL_SETTLE_S)
    return "", ""


class ChildGroup:
    """A child in its own session and process group (WR-04), registered for kill_sessions (WR-09). `stop(reason)` is the
    lease keeper's handle: SIGTERM the group and SIGKILL what is left STOP_GRACE_S later. `close()` forgets the group only
    once every process in a stopped group has exited, so a stopped session leaves no tool running (LEASE-06)."""

    def __init__(self, cmd: list[str], *, cwd, env: dict, stdin=subprocess.PIPE, text: bool = True):
        # text streams are block-buffered, so a short stderr line is invisible until the child exits. The agent
        # session is read unbuffered (text=False) so an extension-load failure can stop it while it is still running.
        self.proc = subprocess.Popen(
            cmd,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=text,
            bufsize=-1 if text else 0,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        self.pgid = self.proc.pid
        self.stopped: list[str] = []
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._killer: threading.Timer | None = None
        self._closed = False
        with _SESSIONS_LOCK:
            _SESSIONS[self.pgid] = self
            stopping = _STOPPING.is_set()
        if stopping:  # spawned after kill_sessions took its snapshot (WR-09)
            self.stop(_stop_reason, grace=0)

    def stop(self, reason: str, *, grace: float | None = None) -> None:
        """Lease keeper / runner shutdown: record `reason` (so the result is never applied) and end the group."""
        with self._lock:
            self.stopped.append(reason)
            self._kill_locked(grace)

    def kill(self, grace: float | None = None) -> None:
        """End the group without recording a lease stop. The runner classifies the result itself (task timeout, an
        extension that failed to load). A second call, or one after `close`, does not restart the grace. `grace=0`
        while a stop is already in progress SIGKILLs now: the timer's backstop must not no-op."""
        with self._lock:
            self._kill_locked(grace)

    def _kill_locked(self, grace: float | None) -> None:
        grace = STOP_GRACE_S if grace is None else grace
        if self._closed:
            return
        if self._deadline is not None:
            if grace == 0:
                kill_group(self.pgid, signal.SIGKILL)
            return
        self._deadline = time.monotonic() + grace
        kill_group(self.pgid, signal.SIGTERM)
        if grace == 0:
            kill_group(self.pgid, signal.SIGKILL)
            return
        # a process that ignores SIGTERM is killed after the grace even when it no longer holds the child's pipes
        self._killer = threading.Timer(grace, kill_group, (self.pgid, signal.SIGKILL))
        self._killer.daemon = True
        self._killer.start()

    def close(self) -> None:
        """After the leader has been reaped: wait out a stopped group (SIGKILL at the grace), then forget it."""
        with self._lock:
            self._closed = True
            deadline, killer = self._deadline, self._killer
        try:
            if deadline is not None:
                _end_group(self.pgid, deadline)
        finally:
            if killer is not None:
                killer.cancel()
            with _SESSIONS_LOCK:
                _SESSIONS.pop(self.pgid, None)


# omp 18.3.1 `-e`: a package that fails to load is only this stderr line (main.ts formatExtensionLoadNotifications),
# rc 0, and the session runs on without it — for ours, without the swarm guard (T-06-06).
# T-06-27: the runner watches stderr while the session runs and stops the group on this line, before the unguarded
# session does any work. The pattern matches a line that has not been newline-terminated yet, so a chunk that ends
# on the message is enough; a match split across reads still hits once both halves are in the window.
OMP_EXTENSION_LOAD_ERROR = re.compile(r"^(?:\x1b\[[0-9;]*m)*(Failed to load extension .*?)(?:\x1b\[[0-9;]*m)*$", re.M)
STRANDED_STALE_S = 6 * 3600  # a legacy IN_PROGRESS row with notes.running but no deadline, older than this, is stranded
RUNNING_DEADLINE_GRACE_S = 30  # past --task-timeout: the live runner's own SIGTERM window, so a peer does not steal it


class StderrScan:
    """Find one omp extension-load failure in a stderr stream that arrives in pieces."""

    def __init__(self, pattern: re.Pattern[str] = OMP_EXTENSION_LOAD_ERROR, window: int = 8192):
        self._pattern = pattern
        self._window = window
        self._buf = ""
        self._message: str | None = None
        self._lock = threading.Lock()
        self.hit = threading.Event()

    @property
    def message(self) -> str | None:
        with self._lock:
            return self._message

    def feed(self, chunk: str) -> str | None:
        with self._lock:
            if self._message is not None or not chunk:
                return self._message
            self._buf = (self._buf + chunk)[-self._window :]
            found = self._pattern.search(self._buf)
            if found:
                self._message = found.group(1)[:500]
                self.hit.set()
            return self._message


def write_grok_prompt(sdir: Path, slug: str, prompt: str) -> Path:
    """The assignment for one grok session: a new 0600 file under SWARM_DIR/prompts (O_EXCL, never reused)."""
    folder = sdir / "prompts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{slug}-{os.urandom(8).hex()}.md"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    return path


def _write_stdin(proc: subprocess.Popen, prompt: str) -> None:
    """stdin is the unbuffered binary pipe of an agent session."""
    try:
        if prompt and proc.stdin is not None:
            proc.stdin.write(prompt.encode())
        if proc.stdin is not None:
            proc.stdin.close()
    except (BrokenPipeError, ValueError, OSError):
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except (BrokenPipeError, ValueError, OSError):
                pass


def _drain(stream, parts: list[str], scan: StderrScan | None, tap: OmpActivity | None = None, read_faults: list[str] | None = None) -> None:
    """Read an unbuffered binary pipe and append decoded text as it arrives, not when the child exits. `scan` and
    `tap` see each piece as it lands; a fault in `tap` (a display feed) never stops the drain. A read fault ends the
    drain and is recorded in `read_faults`."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def seen(piece: str) -> None:
        parts.append(piece)
        if scan is not None:
            scan.feed(piece)
        if tap is not None:
            try:
                tap.feed(piece)
            except Exception:  # noqa: BLE001
                _LOG.warning("activity feed failed", exc_info=True)

    def read_piece() -> bool | None:
        chunk = stream.read(4096)
        if not chunk:
            return True
        text = decoder.decode(chunk)
        if text:
            seen(text)
        return None

    try:
        kernel.unfold(read_piece)
        tail = decoder.decode(b"", final=True)
        if tail:
            seen(tail)
    except (ValueError, OSError) as exc:
        _LOG.warning("session output read failed after %d characters, so it is truncated: %s", sum(map(len, parts)), exc)
        if read_faults is not None:
            read_faults.append(str(exc))


def session_output(runtime: str, stdout: str, stderr: str, returncode) -> tuple[str, dict]:
    meta = {"returncode": returncode, "stderr": (stderr or "")[-2000:]}
    if runtime == "omp":
        text, stream_meta = omp_stream_text(stdout or "")
        meta.update(stream_meta)
        load_error = OMP_EXTENSION_LOAD_ERROR.search(stderr or "")
        if load_error:
            meta.update(extension_error=load_error.group(1)[:500], is_error=True)
        return text, meta
    text = stdout or ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text, meta
    if runtime == "grok" and isinstance(data, dict):
        # grok's --output-format json: the reply is `text`, the session is `sessionId`, and success is stopReason
        # end_turn (there is no is_error). A session that never started is {"type": "error", "message": ...}.
        failed = data.get("type") == "error" or data.get("stopReason") != "end_turn"
        meta.update(
            total_cost_usd=data.get("total_cost_usd"), num_turns=data.get("num_turns"), is_error=failed, session_id=data.get("sessionId")
        )
        return str(data.get("message" if data.get("type") == "error" else "text") or ""), meta
    if isinstance(data, dict):
        meta.update({k: data.get(k) for k in ("total_cost_usd", "duration_ms", "num_turns", "is_error", "session_id")})
        text = data.get("result", "")
    return text, meta


def run_agent_headless(agent: dict, prompt: str, repo: Path, args, *, on_session=None) -> tuple[str, dict]:
    """Run one agent session. `on_session(stop)` is called once the session is spawned and `on_session(None)` once it
    has ended; `stop(reason)` ends the session's process group and makes this raise LeaseStopped (the lease keeper's
    handle on a session whose node the runner no longer holds). A stopped session returns only once its whole process
    group is gone. The leader exiting is not the end of the session: a tool child can keep the pipes open, so the
    drains are waited out until they finish or the task deadline. A deadline that arrives with a drain still blocked
    is a timeout, and close reaps the group because that kill set a deadline."""
    runtime = resolve_runtime(getattr(args, "runtime", "auto"))
    prompt_file = write_grok_prompt(swarm_dir(repo), agent["slug"], prompt) if runtime == "grok" else None
    try:
        extra = {} if prompt_file is None else {"prompt_file": prompt_file}  # other runtimes keep their call shape
        cmd, env, cwd = headless_command(runtime, agent, repo, swarm_dir(repo), args, **extra)
        try:
            # own session: a timeout kills the whole group, omp's tool processes and MCP servers included (WR-04)
            group = ChildGroup(cmd, cwd=cwd, env=env, text=False)
        except OSError as e:
            raise SwarmError(ErrorCode.E_DEP, f"cannot spawn {cmd[0]} ({e.strerror or e})") from e
    except BaseException:
        if prompt_file is not None:
            prompt_file.unlink(missing_ok=True)
        raise
    # grok's prompt is in its file, so its stdin carries nothing but the end-of-input the pump sends
    stdin_prompt = "" if prompt_file is not None else prompt
    proc = group.proc
    out_parts: list[str] = []
    err_parts: list[str] = []
    read_faults: list[str] = []  # P3-18: a drain that failed mid-read; the output it returns is partial
    # omp only: a load failure is a stderr line while the session keeps going. Read it as it arrives and stop the
    # group then, so the unguarded session does not get as far as a tool call (T-06-27).
    scan = StderrScan() if runtime == "omp" else None
    # progress for the scheduler's telemetry: omp's `--mode json` stdout is read line by line while it runs (the final
    # result is still extracted from the whole stream by omp_stream_text); other runtimes report elapsed time only
    handle = current_run()
    tap = None
    if handle is not None:
        handle.streams = runtime == "omp"
        handle.started(runtime)
        tap = OmpActivity(handle.activity) if runtime == "omp" else None
    pumps = [
        threading.Thread(target=_write_stdin, args=(proc, stdin_prompt), daemon=True),
        threading.Thread(target=_drain, args=(proc.stdout, out_parts, None, tap, read_faults), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err_parts, scan, None, read_faults), daemon=True),
    ]
    drains = pumps[1:]  # stdout and stderr; the leader's exit does not finish either while a tool holds the pipe

    def session_end() -> str | None:
        """One look at the running session: how it ended, or None after a short wait while it has not."""
        if scan is not None and scan.hit.is_set():
            group.kill()  # not stop(): this is not a lost lease, and the result is refused as E-POLICY below
            return "extension"
        if group.stopped:  # the lease keeper already signalled the group
            return "stopped"
        leader_done = proc.poll() is not None
        drains_done = not any(pump.is_alive() for pump in drains)
        # A tool that outlived the leader still holds the pipes. Wait for both drains, and if the task deadline
        # arrives first, kill the group so close() reaps it instead of forgetting a live child.
        if time.monotonic() >= deadline and not (leader_done and drains_done):
            group.kill()
            return "timeout"
        if leader_done and drains_done:
            return "exited"
        if scan is not None:
            scan.hit.wait(0.05)
        else:
            time.sleep(0.05)
        return None

    def join_pump(pump: threading.Thread) -> None:
        if pump.ident is not None:  # join() raises on a thread that was never started
            pump.join(timeout=STOP_GRACE_S + 2)

    try:
        if on_session is not None:
            on_session(group.stop)
        kernel.each(lambda pump: pump.start(), pumps)
        deadline = time.monotonic() + args.task_timeout
        timed_out = kernel.unfold(session_end) == "timeout"
        try:
            proc.wait(timeout=STOP_GRACE_S + 2)
        except subprocess.TimeoutExpired:
            group.kill(grace=0)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _LOG.warning("child pid %s did not exit after SIGKILL; abandoned", proc.pid)
    finally:
        kernel.each(join_pump, pumps)
        if on_session is not None:
            on_session(None)
        group.close()
        if prompt_file is not None:
            prompt_file.unlink(missing_ok=True)  # the assignment never outlives its session
    out, err = "".join(out_parts), "".join(err_parts)
    # T-06-10: the live path records the producing runtime and argv like --dry-run does, so a stored
    # result names what produced it. Last so a session payload can never clobber the runner's own keys.
    live = {"runtime": runtime, "argv": cmd}
    if read_faults:  # a drain lost its pipe mid-read: what the session wrote is partial
        live["truncated"] = True
    if timed_out:
        text, meta = session_output(runtime, out, err, proc.returncode)
        raise AgentTimeout(cmd, args.task_timeout, text, {**meta, **live, "timed_out": True})
    text, meta = session_output(runtime, out, err, proc.returncode)
    meta = {**meta, **live}
    if scan is not None and scan.message:
        meta.setdefault("extension_error", scan.message)
        meta["is_error"] = True
    if group.stopped:  # a result finished under a lease the runner no longer holds is never applied
        raise LeaseStopped(group.stopped[0], text, {**meta, "lease_stopped": group.stopped[0]})
    return text, meta


def dry_run_invocation(task: dict, agent: dict, repo: Path, sdir: Path, args) -> dict:
    """--dry-run: print the exact session invocation (key-var unsets, env deltas, argv, stdin file) to stderr as a
    replayable `env -u … K=V … argv < file` line, then where the session's SUBSTRATE_TOKEN comes from; spawn nothing.
    The token's value is never printed: a replay sources the agent's env file for it."""
    runtime = resolve_runtime(getattr(args, "runtime", "auto"))
    slug = agent["slug"]
    # grok's live assignment file is created per run; the dry run names where it will go
    placeholder = sdir / "prompts" / f"{slug}-<id>.md" if runtime == "grok" else None
    extra = {} if placeholder is None else {"prompt_file": placeholder}
    cmd, env, _cwd = headless_command(runtime, agent, repo, sdir, args, **extra)
    token, source, problem = workspace.credential(agent["id"], repo, os.environ)
    # names only: the live child env drops these, so a replay from the runner's shell must too (WR-06, INST-03).
    # SUBSTRATE_TOKEN is not unset only when the agent has an own credential: the operator sources the agent's env file
    # for it before replay. When the agent has no credential, the runner's token is unset so replay does not borrow it.
    stripped = [
        *AGENT_SESSION_STRIPPED,
        *CONTROL_SECRET_ENV,
        *sorted(filter(controller_secret, os.environ)),
        *sorted(k for k in os.environ if workspace.carries_token(k) and (token is not None and k != workspace.TOKEN or token is None)),
    ]
    unset = " ".join(f"-u {k}" for k in stripped)
    disabled = (env.get("SUBSTRATE_DISABLED") or "").strip() == "1"
    if runtime == "omp" and not disabled and workspace.projected_mcp(repo, runtime) and token is not None:
        env["SWARM_SUBSTRATE_AGENT"] = slug
    else:
        env.pop("SWARM_SUBSTRATE_AGENT", None)
    keys = [*CHILD_ENV_KEYS, *(["SWARM_SUBSTRATE_AGENT"] if "SWARM_SUBSTRATE_AGENT" in env else [])]
    deltas = " ".join(f"{k}={shlex.quote(env[k])}" for k in keys if k in env)
    stdin = sdir / "assignments" / f"{task['task_id']}.a{task['attempt']}.md"
    print(
        f"dry-run {task['task_id']} [{agent['id']}]: env {unset} {deltas} {shlex.join(cmd)} < {shlex.quote(str(stdin))}",
        file=sys.stderr,
        flush=True,
    )
    source_str = f"from {source}" if token is not None else f"none ({problem})"
    print(f"dry-run {task['task_id']} [{agent['id']}] SUBSTRATE_TOKEN: {source_str}", file=sys.stderr, flush=True)
    return {"dry_run": True, "runtime": runtime, "argv": cmd}


def canned_result(task: dict, agent: dict) -> str:
    notes = task["notes_json"]
    if notes.get("gate"):
        fails = simulated_failures()
        verdicts = {}
        def verdict_for(t: str) -> dict:
            if f"{t}:{notes['gate']}" in fails:
                return {
                    "verdict": "fail",
                    "findings": [{"id": "SIM-1", "severity": "major", "kind": "functional", "summary": "simulated gate failure"}],
                }
            return {"verdict": "pass", "findings": []}

        verdicts = {t: verdict_for(t) for t in notes["gate_for"]}
        payload = {
            "gate": notes["gate"],
            "task_id": task["task_id"],
            "state": "IN_REVIEW",
            "verdicts": verdicts,
            "summary_md": f"dry-run {notes['gate']} gate",
        }
    else:
        payload = {
            "task_id": task["task_id"],
            "state": "IN_REVIEW",
            "outputs": [{"kind": task["capability"], "uri": f"dry://{task['task_id']}", "version": "1", "digest": ""}],
            "metrics": {},
            "summary_md": f"dry-run output of {agent['id']} for {task['title']}",
        }
        if task["capability"] == "code.patch":
            payload["outputs"][0]["digest"] = "sha256:dry-run"
            payload["evidence"] = {
                "tests": {"command": "dry-run", "exit_code": 0, "passed": 1, "failed": 0},
                "deslop": {"performed": True, "tool": "dry-run"},
            }
    workbooks = notes.get("required_workbooks") or []
    if workbooks:
        def digest_of(path: str) -> str | None:
            try:
                return hashlib.sha256(Path(path).read_bytes()).hexdigest()
            except OSError:
                return None

        payload["workbook_digests"] = {path: found for path in workbooks if (found := digest_of(path)) is not None}
    return f"dry-run\n```json\n{json.dumps(payload)}\n```"


def run_gate_script(task, repo, sdir, *, dry_run, per_target_findings=None, timeout=300, on_process=None,
                    ownership_generation: int | None = None) -> None:
    """Run the gate task's real gate script on its own id with the runner's keys (D-12/D-13): with --dry-run in a
    runner dry-run, otherwise after the agent session while the gate task is still leased. The script derives and
    records the verdict; per_target_findings adds the agent's findings as gate input. `on_process` works as
    run_agent_headless's `on_session`: the lease keeper stops a gate script whose task lost its lease, and this raises
    LeaseStopped."""
    gate = task["notes_json"]["gate"]
    script = ROOT / "scripts" / f"{GATE_SCRIPTS[gate]}.py"
    cmd = [
        sys.executable,
        str(script),
        *(["--dry-run"] if dry_run else []),
        "--task-id",
        task["task_id"],
        "--correlation-id",
        task["correlation_id"],
        "--root",
        str(repo),
        "--json",
    ]
    def path_args(path: str) -> tuple[str, str]:
        if gate not in ("review", "security"):
            raise SwarmError(ErrorCode.E_CONTRACT, "subject_paths only apply to review and security", task_id=task["task_id"])
        return "--path", path

    cmd += [part for path in task["notes_json"].get("subject_paths") or [] for part in path_args(path)]

    if per_target_findings is not None:
        cmd += ["--per-target-findings", str(per_target_findings)]
    # the autonomous hook starts this runner with SWARM_CHILD=1; the runner's own gate run must still record
    # T-06-19: the gate's own --task-id and --correlation-id are passed below; an inherited default must not name the parent's task
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("SWARM_AGENT_SESSION", "SWARM_CHILD", "SWARM_TASK_ID", "SWARM_CORRELATION_ID", OWNERSHIP_GENERATION_ENV)
    }
    env["SWARM_DIR"] = str(Path(sdir).resolve())
    generation = ownership_generation if ownership_generation is not None else os.environ.get(OWNERSHIP_GENERATION_ENV)
    if generation is not None:
        env[OWNERSHIP_GENERATION_ENV] = str(generation)
    group = ChildGroup(cmd, cwd=None, env=env, stdin=subprocess.DEVNULL)
    try:
        if on_process is not None:
            on_process(group.stop)
        try:
            out, err = group.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            reap_group(group.proc)
            raise
    finally:
        if on_process is not None:
            on_process(None)
        group.close()
    if group.stopped:  # verdicts it wrote before the stop never approve anything: this gate task's result is refused
        raise LeaseStopped(group.stopped[0], "", {"lease_stopped": group.stopped[0]})
    rc = group.proc.returncode
    if rc == 2 or rc < 0 or rc >= 129:  # 1 means findings; signals must never accept a partially written release plan
        raise SwarmError(ErrorCode.E_CONTRACT, f"{script.name} failed (exit {rc}): {(out or err)[-400:]}", task_id=task["task_id"])


FINDINGS_GATES = ("review", "quality", "security")


def _evidence_candidates(results: Path, tid: str, attempt: int, suffix: str):
    """Candidate evidence paths in order: the canonical name first, then `.r<n>` suffixes."""
    return chain(
        (results / f"{tid}.a{attempt}{suffix}",),
        (results / f"{tid}.a{attempt}.r{n}{suffix}" for n in count(1)),
    )


def evidence_path(sdir, tid: str, attempt: int, suffix: str = ".md") -> Path:
    """Evidence path that never overwrites: `results/<tid>.a<attempt><suffix>` on first write,
    `results/<tid>.a<attempt>.r<n><suffix>` once a same-attempt redispatch finds it taken, so the
    prior attempt's file stays readable (T-06-10). No reader depends on the exact name: post-mortem
    and debug tooling list the directory. Single-threaded probe only: concurrent writers MUST use
    write_evidence, which reserves the path with O_EXCL instead of check-then-write."""
    results = Path(sdir) / "results"
    return next(path for path in _evidence_candidates(results, tid, attempt, suffix) if not path.exists())


def write_evidence(sdir, tid: str, attempt: int, text: str | None, suffix: str = ".md") -> Path:
    """Atomically reserve a fresh evidence path and write through the reserving handle, so two
    runners on the same IN_PROGRESS rework task (same attempt) never share a path: the loser of
    the O_EXCL race takes the next suffix. Uncontended writes keep the canonical name.
    Agent output (`.md` evidence) is secret-redacted on the way to disk, like every run-log payload (AC12); the
    structured `.findings.json` is a machine input of the gate scripts and is written as given."""
    if suffix == ".md":
        text = redact_text(text or "")
    results = Path(sdir) / "results"
    results.mkdir(parents=True, exist_ok=True)
    def reserve(path: Path) -> Path | None:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text or "")
        return path

    return kernel.first(reserve, _evidence_candidates(results, tid, attempt, suffix))  # endless: it always answers


def gate_findings_file(task: dict, text: str, sdir: Path, emit) -> Path | None:
    """Review, quality and security gates: write {target: [findings]} — what the agent reported under verdicts{}
    for each gate_for target — to results/<tid>.a<N>.findings.json for the gate script's --per-target-findings, so
    an agent-reported failure reaches the recorded verdict and fails only its own target (WR-14). Normalization fails closed and reports every change (WR-16/WR-17):
    - an entry fails its target unless its verdict is in results.PASS_VERDICTS (pass, A09's legacy approve;
      case-insensitive — request_changes, block, waive, unknown and missing verdicts fail); a failing entry
      without a finding of major or worse gets one synthesized major finding (results.agent_findings, IN-15),
      reported in gate.findings.synthesized;
    - a severity outside SEVERITIES (case-insensitive) or a non-object finding counts as major;
    - a missing severity counts as major under a failing entry, else minor;
    - findings under a key that is not a gate_for id cannot be attributed, so they apply to every target.
    Changes emit one gate.findings.coerced event; unattributed keys emit gate.findings.unattributed.
    None for the release gate or when the session left no parseable result. The agent's verdicts never count:
    the gate script still derives each verdict."""
    notes = task["notes_json"]
    if notes.get("gate") not in FINDINGS_GATES:
        return None
    result = parse_result(text or "")
    if result is None:
        return None
    verdicts = result.get("verdicts")
    verdicts = verdicts if isinstance(verdicts, dict) else {}
    gate_for = list(notes.get("gate_for", []))
    coerced: list[dict] = []
    synthesized: list[dict] = []

    def entries(key: str, applied_to: list[str]) -> list[tuple[object, bool]]:
        if key not in verdicts:
            return []
        v = verdicts[key]
        items, synth = agent_findings(v)
        if synth:
            synthesized.append({"key": key, "verdict": agent_verdict(v), "applied_to": applied_to})
        failed = agent_failed(v)
        return [(f, failed) for f in items]

    def normalize(f, failed: bool) -> dict:
        if not isinstance(f, dict):
            coerced.append({"from": "non-object", "to": "major"})
            return {"severity": "major", "kind": "semantic", "summary": str(f)[:300]}
        sev = f.get("severity")
        if isinstance(sev, str) and sev.lower() in SEVERITIES:
            return {**f, "severity": sev.lower()}
        to = "major" if sev is not None or failed else "minor"
        coerced.append({"from": "missing" if sev is None else str(sev), "to": to})
        return {**f, "severity": to, "evidence": f"{f.get('evidence') or ''} [agent severity {sev!r}]".strip()}

    stray = sorted(k for k in verdicts if k not in gate_for)
    unattributed = [normalize(f, failed) for k in stray for f, failed in entries(k, gate_for)]
    def deduplicated(target: str) -> list[dict]:
        unique: dict[str, dict] = {}  # the first of equal findings stands, in first-seen order
        kernel.each(
            lambda f: unique.setdefault(json.dumps(f, sort_keys=True, default=str), f),
            [normalize(f, failed) for f, failed in entries(target, [target])] + unattributed,
        )
        return list(unique.values())

    per_target = {target: deduplicated(target) for target in gate_for}
    if coerced:
        emit("gate.findings.coerced", {"task_id": task["task_id"], "coerced": coerced})
    if synthesized:
        emit("gate.findings.synthesized", {"task_id": task["task_id"], "synthesized": synthesized})
    if stray:
        emit(
            "gate.findings.unattributed", {"task_id": task["task_id"], "keys": stray, "applied_to": gate_for, "findings": len(unattributed)}
        )
    path = write_evidence(sdir, task["task_id"], task["attempt"], json.dumps(per_target, indent=2), ".findings.json")
    return path


def dispatchable(
    store: TaskStore, corr: str, emit, handoffs=None, *, skip=frozenset(), stop_requested: Callable[[], bool] | None = None
) -> list[dict]:
    """Tasks to dispatch now: ready (PLANNED/RETRY with their dependencies met), reworks, and FAILED tasks with attempts
    left (moved to RETRY here); FAILED tasks out of attempts are escalated. Tasks named in `skip` (the scheduler's
    in-flight dispatches) are left exactly as they are.

    `stop_requested`, when given, is asked before each next task and before a FAILED task's retry or escalation is
    admitted. An admitted task finishes its transition, emit, packet and settlement; on a stop, the tasks gathered so
    far are returned and nothing more is admitted."""
    dataplane.sweep(store)
    ready = [t for t in store.ready(corr) if t["task_id"] not in skip]

    def stopping() -> bool:
        return stop_requested is not None and stop_requested()

    def admit_rework(t: dict) -> bool | None:
        """True on a stop, which ends the whole admission; None to go on."""
        if stopping():
            return True
        if t["task_id"] not in skip and t["notes_json"].get("running") is None and store.deps_satisfied(t):
            ready.append(t)
        return None

    def escalate(tid: str) -> None:
        leases = handoffs.leases if handoffs is not None else None
        # FAILED normally released the lease already. If one remains, keep it until the escalation packet lands.
        with leases.transition(tid) if leases is not None else nullcontext():
            store.transition(tid, S.ESCALATED, reason="max_attempts reached")
            emit(
                "escalation.request",
                {
                    "task_id": tid,
                    "reason_code": "E-CONTRACT",
                    "evidence": ["max_attempts reached"],
                    "options": ["human review", "cancel", "re-plan"],
                },
            )
            if handoffs is not None:
                failed = [h["reason"] for h in store.history(tid) if h["to_state"] == S.FAILED.value]
                handoffs.escalated(
                    tid, reason="max_attempts reached" + (f"; last failure: {failed[-1]}" if failed and failed[-1] else "")
                )
            if leases is not None:
                leases.settle(tid)

    def admit_failed(t: dict) -> bool | None:
        if stopping():
            return True
        if t["task_id"] in skip or dataplane.holds_retry(store, t):
            return None
        t = store.get(t["task_id"])  # a released quarantine raises the ceiling
        if t["attempt"] < t["max_attempts"]:
            store.transition(t["task_id"], S.RETRY, reason="auto-retry")
            ready.append(store.get(t["task_id"]))
        else:
            escalate(t["task_id"])
        return None

    # rework tasks sit in IN_PROGRESS with no running session; treat them as ready too
    if kernel.first(admit_rework, store.list(correlation_id=corr, state=S.IN_PROGRESS.value)):
        return ready
    kernel.first(admit_failed, store.list(correlation_id=corr, state=S.FAILED.value))
    return ready


# X5 cost distributions: consult swarm.cost_model (PLAN API: distributions,
# order_wave, detect_drift, scorecard) when it has landed; absent/unusable, a
# thin history, or an X1-down index all fall back to the W1 point order below
# (fail-open, no new required args, never changes the no-model path).
_COST_MIN_SAMPLES = 5  # per-archetype history rows before distributions govern (thin-data rule)
_COST_TERMINAL_STATES = frozenset({"DONE", "APPROVED"})  # states with a usable actual duration


def _cost_policy() -> dict[str, Any]:
    """X5 cost policy knobs: p95-on-critical-path + drift band, env-overridable, fail-open defaults."""
    try:
        band = float(os.environ.get("SWARM_COST_DRIFT_BAND", "0.25"))
    except (TypeError, ValueError):
        band = 0.25
    if not band > 0:
        band = 0.25
    try:
        min_samples = int(os.environ.get("SWARM_COST_MIN_SAMPLES", str(_COST_MIN_SAMPLES)))
    except (TypeError, ValueError):
        min_samples = _COST_MIN_SAMPLES
    if min_samples < 1:
        min_samples = _COST_MIN_SAMPLES
    critical_p95 = os.environ.get("SWARM_COST_CRITICAL_P95", "1").strip().lower() not in ("0", "false", "no")
    return {"critical_p95": critical_p95, "band": band, "min_samples": min_samples}


def _cost_archetype(task: dict) -> str:
    """Distribution archetype: the capability head (PLAN X5 §Design)."""
    head = str(task.get("capability") or "").split(".")[0].strip()
    return head or "unknown"


def _cost_samples(store) -> dict[str, list[float]]:
    """Per-archetype actual durations from terminal tasks (the scorecard's duration source).

    Local TaskStore history (created/updated + transitions ts) until the index
    history surface lands; a row whose duration is unusable is skipped, never fatal.
    """
    samples: dict[str, list[float]] = {}
    try:
        rows = store.list()
    except Exception:
        return {}
    def sample(task) -> None:
        try:
            if task.get("state") not in _COST_TERMINAL_STATES:
                return
            duration = float(task.get("updated_at") or 0) - float(task.get("created_at") or 0)
            if duration < 0:
                return
            samples.setdefault(_cost_archetype(task), []).append(duration)
        except Exception:  # noqa: BLE001 - one bad row never poisons the distribution
            return

    kernel.each(sample, rows)
    return samples


def _cost_is_thin(dists, needed: set[str], samples: dict[str, list[float]], min_samples: int) -> str | None:
    """Thin-data reason, or None when every wave archetype has governing history."""
    if isinstance(dists, dict) and dists.get("thin"):
        return "thin-history"
    if any(len(samples.get(archetype) or []) < min_samples for archetype in needed):
        return "thin-history"
    return None


def _cost_consult(ids: list[str], by_id: dict, samples: dict[str, list[float]], policy: dict[str, Any]):
    """Distribution order for one wave, or (None, None, mark) to keep the W1 point order.

    The mark always carries mode point|distribution plus the reason; the no-model
    path returns reason no-model so the caller emits the byte-identical W1 record.
    An X1-down/degraded index defers to point order, never fails.
    """
    try:
        from swarm import cost_model as _cost
    except Exception:  # noqa: BLE001 - module not yet landed: W1 path unchanged
        return None, None, {"mode": "point", "reason": "no-model"}
    try:
        from swarm import store_capabilities as _capabilities

        if _capabilities.get("index") in ("degraded", "down"):
            return None, None, {"mode": "point", "reason": "x1-index-deferred"}
    except Exception:  # noqa: BLE001 - map absent/unreadable: local history still governs
        pass
    dist_fn = getattr(_cost, "distributions", None)
    order_fn = getattr(_cost, "order_wave", None)
    if not callable(dist_fn) or not callable(order_fn):
        return None, None, {"mode": "point", "reason": "no-model-api"}
    counts = {archetype: len(durations) for archetype, durations in samples.items()}
    try:
        dists = dist_fn(samples)
    except Exception as exc:  # noqa: BLE001 - fail-open: point order with the cause marked
        return None, None, {"mode": "point", "reason": "distributions-failed",
                            "error": type(exc).__name__, "samples": counts}
    # by_id maps task_id -> (task, agent); the archetype comes from the task dict.
    pairs = (by_id.get(task_id) for task_id in ids)
    tasks = (pair[0] if isinstance(pair, (tuple, list)) else pair for pair in pairs)
    needed = {_cost_archetype(task) for task in tasks if isinstance(task, dict)}
    thin = _cost_is_thin(dists, needed, samples, int(policy.get("min_samples") or _COST_MIN_SAMPLES))
    if thin is not None:
        return None, None, {"mode": "point", "reason": thin, "policy": policy, "samples": counts}
    try:
        result = order_fn(ids, dists, policy)
    except TypeError:
        try:
            result = order_fn(ids, dists)
        except Exception as exc:  # noqa: BLE001 - fail-open
            return None, None, {"mode": "point", "reason": "order-failed",
                                "error": type(exc).__name__, "samples": counts}
    except Exception as exc:  # noqa: BLE001 - fail-open
        return None, None, {"mode": "point", "reason": "order-failed",
                            "error": type(exc).__name__, "samples": counts}
    try:
        ordered = list(result[0])
        predicted = result[1]
        meta = result[2] if len(result) > 2 else {}
    except Exception:  # noqa: BLE001 - unusable return shape: point order stands
        return None, None, {"mode": "point", "reason": "order-unparseable", "samples": counts}
    if set(ordered) != set(ids) or len(ordered) != len(ids):
        return None, None, {"mode": "point", "reason": "order-membership", "samples": counts}
    info: dict[str, Any] = {"mode": "distribution", "policy": policy, "samples": counts}
    if isinstance(meta, dict):
        info["meta"] = meta
    return ordered, predicted, info


def _fabric_order_batch(batch: list[tuple[dict, dict]], store=None) -> list[tuple[dict, dict]]:
    """Reorder one selected batch longest-first via ``fabric.order_wave``; emit one predicted-makespan runlog line.

    Estimates come from each task's ``notes["cost_estimate"]`` (``{seconds, source}``); a missing entry takes
    fabric's default. Only already-selected members are reordered, so claims and dependencies are untouched.

    X5: when a store is given and ``swarm.cost_model`` has landed with governing
    history, the distribution order replaces the point order and the record is
    marked ``cost.mode=distribution`` (line suffix ``cost-dist``); a thin or
    missing history, an X1-down index, or an unusable module keeps the point
    order and marks ``cost.mode=point`` with the reason. With no store, or no
    module, the record is byte-identical to the W1 shape.

    One ``wave.predicted`` runlog record per call (per wave) carries the line
    ``wave predicted_makespan_s=<n> (fabric)``; actual makespans are telemetry's, from task durations.
    The record joins to those actuals on ``task_ids`` for the X5 scorecard.
    Fail-open: any failure returns the batch as selected.
    """
    if len(batch) < 1:
        return batch
    try:
        from swarm import fabric as _fabric
        from swarm import runlog as _runlog

        estimates: dict[str, Any] = {
            task["task_id"]: entry
            for task, _agent in batch
            if (entry := (task.get("notes_json") or {}).get("cost_estimate")) is not None
        }
        ordered_ids, predicted = _fabric.order_wave([t["task_id"] for t, _a in batch], estimates)
        by_id = {t["task_id"]: pair for pair in batch for t in [pair[0]]}
        cost_info: dict[str, Any] | None = None
        if store is not None:
            policy = _cost_policy()
            dist_ordered, dist_predicted, cost_info = _cost_consult(
                [t["task_id"] for t, _a in batch], by_id, _cost_samples(store), policy
            )
            if dist_ordered is not None:
                ordered_ids, predicted = dist_ordered, dist_predicted
        reordered = [by_id[tid] for tid in ordered_ids if tid in by_id]
        if len(reordered) != len(batch):  # defensive: never drop or invent a member
            reordered = batch
        line = f"wave predicted_makespan_s={predicted} (fabric)"
        payload: dict[str, Any] = {
            "predicted_makespan_s": predicted,
            "line": line,
            "task_ids": ordered_ids,
            "correlation_id": (batch[0][0].get("correlation_id") if batch else None),
        }
        if cost_info is not None and cost_info.get("reason") != "no-model":
            payload["cost"] = cost_info
            if cost_info.get("mode") == "distribution":
                line = f"wave predicted_makespan_s={predicted} (cost-dist)"
                payload["line"] = line
        try:
            _runlog.emit("wave.predicted", payload, source="swarm.fabric")
        except Exception:  # noqa: BLE001 - the prediction line never disturbs dispatch
            pass
        return reordered
    except Exception:  # noqa: BLE001 - fabric absence degrades to the selected order
        return batch


def select_batch(
    store: TaskStore,
    ready: list[dict],
    max_parallel: int,
    leases,
    *,
    running: dict[str, int] | None = None,
    claims: ClaimStore | None = None,
    skipped: dict[str, str] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> tuple[list[tuple[dict, dict]], list[str]]:
    """(task, agent) pairs to dispatch now, and the tasks left waiting on a lease.

    `max_parallel` is the number of free global slots. The same agent fills more than one of them, up to that
    agent's manifest `max_parallel` less its `running` replicas (agent id -> sessions already in flight); a class that
    is at its ceiling does not consume a slot and does not block a later task of a different class. With `claims` (the
    scheduler's ClaimTable), a task whose notes.claims overlap a held exclusive claim waits, so conflicting tasks never
    run together; a malformed claim blocks the task rather than running it unclaimed. With leases on, each selected
    task must first hold its node (or run unleased when the substrate cannot answer). A denied, refused or busy claim
    leaves the task where it is (PLANNED/RETRY, or IN_PROGRESS for a rework) without taking a slot, for a later pass
    or run (LEASE-05).

    `skipped`, when given, receives {task_id: reason} for every task left out: `no-free-slot`,
    `class-ceiling:<agent>`, `claim-conflict:<holder task>`, `lease:<status>`.

    `stop_requested`, when given, is asked before each candidate and again before its lease is requested. A candidate
    stopped there gives its claims back and selection ends. A candidate granted its lease is selected before the loop
    looks again, so every returned pair holds a real lease; the caller owns each pair it does not submit. If this call
    raises, it gives back the claims and leases it took for its candidates before the exception propagates."""
    batch, waiting, slots, replicas = [], [], max_parallel, dict(running or {})
    skip = skipped if skipped is not None else {}
    open_tid: str | None = None  # the candidate holding a claim or lease that has not joined batch yet
    def consider(t: dict) -> bool | None:
        """Select `t`, or leave it waiting. True ends the selection (a stop); None goes on to the next candidate."""
        nonlocal slots, open_tid
        if stop_requested is not None and stop_requested():
            return True
        tid = t["task_id"]
        if slots <= 0:
            skip.setdefault(tid, "no-free-slot")
            return None
        try:
            owner = dataplane.assignee(store, t)
            try:
                agent = get_agent(owner) if owner else resolve_agent(t)
            except (KeyError, IndexError):
                agent = resolve_agent(t)  # stale award owner (agent left the manifest): static routing may still serve it
        except (KeyError, IndexError):
            store.transition(tid, S.BLOCKED, reason="no agent for capability")
            slots -= 1
            return None
        ceiling = max(1, int(agent.get("max_parallel") or 1))
        if replicas.get(agent["id"], 0) >= ceiling:
            skip[tid] = f"class-ceiling:{agent['id']}"
            return None  # a later task of another class can still take a free global slot
        if claims is not None:
            try:
                wanted = parse_claims(t["notes_json"])
            except ValueError as e:
                store.transition(tid, S.BLOCKED, reason=f"E-INPUT: invalid notes.claims: {e}"[:500])
                slots -= 1
                return None
            taken = claims.acquire(tid, wanted)
            if not taken.ok:
                skip[tid] = f"claim-conflict:{taken.conflicts[0].owner}"
                return None
        open_tid = tid
        if stop_requested is not None and stop_requested():  # stopped before any lease: nothing of this one is held
            if claims is not None:
                claims.release(tid)
            return True
        if leases is not None:
            claim = leases.acquire(t, agent["id"])
            if not claim.dispatch:
                if claims is not None:
                    claims.release(tid)
                holder = (claim.holder or {}).get("session_id")
                waiting.append(f"{tid}: {claim.status}" + (f" (held by {holder})" if holder else ""))
                skip[tid] = f"lease:{claim.status}"
                open_tid = None
                return None
        deferred = dataplane.admit(store, t)
        if deferred:
            if claims is not None:
                claims.release(tid)
            if leases is not None:
                leases.settle(tid)
            skip[tid] = deferred
            open_tid = None
            return None
        if not take_agent_slot(replicas, agent["id"], ceiling):
            if claims is not None:
                claims.release(tid)
            skip[tid] = f"class-ceiling:{agent['id']}"
            open_tid = None
            return None
        batch.append((t, agent))
        open_tid = None
        slots -= 1
        return None

    def give_back(held: str) -> None:
        if claims is not None:
            claims.release(held)
        if leases is not None:
            leases.settle(held)

    try:
        kernel.first(consider, ready)
    except BaseException:
        # the batch is never handed back, so none of it is the caller's: give back what it and the candidate in progress
        # hold, then re-raise
        kernel.each(give_back, [t["task_id"] for t, _agent in batch] + ([open_tid] if open_tid is not None else []))
        raise
    return _fabric_order_batch(batch, store), waiting


def _run_foreign_dispatch(store, task, prompt, sdir, args, ctx, watch):
    """Dispatch one task to a foreign executor (SW-5) and fold its result.

    The task names its executor in notes["executor"]
    (swarm-foreign-dispatch.v1). The dispatch is offered on the file
    surface under the run's state dir; this polls the surface until
    the foreign side completes, fails, reports blocked, or the wait
    bound (the lease TTL by default) expires — a wait is a BLOCKED
    result with the waiting-on-foreign record persisted to the
    task's notes, never a lost node. Returns (text, meta) in the
    session shape so the caller's validation and gate flow proceed
    unchanged.
    """
    from datetime import datetime, timezone

    from swarm import foreign_dispatch

    tid = task["task_id"]
    executor = task["notes_json"].get("executor") or {}
    outbox = Path(getattr(args, "foreign_outbox", None) or (Path(sdir) / "foreign"))
    surface = foreign_dispatch.OutboxSurface(outbox)
    acceptance = task.get("acceptance")
    if isinstance(acceptance, str):
        acceptance = [acceptance]
    ttl = executor.get("ttl_s")
    if not isinstance(ttl, int) or isinstance(ttl, bool):
        ttl = foreign_dispatch.DEFAULT_TTL_S
    try:
        envelope = foreign_dispatch.build_dispatch(
            correlation_id=str(task.get("correlation_id") or getattr(ctx, "correlation_id", "")),
            graph_id=None,
            node_id=tid,
            attempt=int(task.get("attempt") or 1),
            executor=executor,
            brief=prompt,
            acceptance=acceptance or [],
            now=datetime.now(timezone.utc),
            ttl_s=ttl,
            rework_loops=int(task.get("rework_loops") or 0),
            claim_window_s=float(getattr(args, "foreign_wait_s", 0) or 0),
        )
    except SwarmError as exc:
        return "", {"returncode": 1, "foreign_error": str(exc)}
    surface.offer(envelope)
    dispatch_id = envelope["dispatch_id"]
    ctx.emit("foreign.dispatched", {"task_id": tid, "dispatch_id": dispatch_id, "executor": envelope["executor"]})
    poll_s = float(getattr(args, "foreign_poll_s", 2.0) or 2.0)
    wait_s = float(getattr(args, "foreign_wait_s", 0) or envelope["lease"]["ttl_s"])
    deadline = time.monotonic() + wait_s
    result = None
    run = current_run()
    if run is not None:
        run.waiting("foreign", dispatch_id=dispatch_id, target=str(envelope["executor"].get("target") or ""))

    def poll_surface() -> bool | None:
        nonlocal result
        watch.check("", {})
        result = surface.result_of(dispatch_id)
        if result is not None or time.monotonic() >= deadline:
            return True
        time.sleep(min(poll_s, max(0.05, deadline - time.monotonic())))
        return None

    try:
        kernel.unfold(poll_surface)
    finally:
        if result is None:  # wait bound, cancel or lost lease: a later worker must not run this offer
            surface.withdraw(dispatch_id, now=datetime.now(timezone.utc))

    def _text(payload: dict) -> str:
        return "foreign dispatch " + dispatch_id + "\n```json\n" + json.dumps(payload) + "\n```"

    if result is not None and result.get("state") in ("completed", "failed"):
        store.set_notes(tid, foreign_wait=None)  # resolved: a stale note must not re-project the task to waiting_foreign
        if run is not None:
            run.resumed("foreign")  # a blocked or unanswered dispatch stays waiting on the foreign side
    if result is not None and result.get("state") == "completed":
        ctx.emit("foreign.completed", {"task_id": tid, "dispatch_id": dispatch_id,
                                       "artifacts": result.get("artifacts") or []})
        outputs = [{"kind": "foreign-artifact", "uri": a} for a in result.get("artifacts") or []]
        return _text({"task_id": tid, "state": "IN_REVIEW",
                      "summary_md": result.get("summary_md") or "foreign executor completed",
                      "outputs": outputs}), {"returncode": 0, "foreign_dispatch": dispatch_id}
    if result is not None and result.get("state") == "failed":
        return _text({"task_id": tid, "state": "FAILED",
                      "summary_md": result.get("summary_md") or "foreign executor failed",
                      "error": {"code": "E-CONTRACT",
                                "message": (result.get("summary_md") or "foreign executor failed")[:500]}}), \
            {"returncode": 0, "foreign_dispatch": dispatch_id}
    # Blocked (foreign-reported) or still waiting at the bound: the node
    # is explained by the taxonomy record, persisted on the task.
    now = datetime.now(timezone.utc)
    wait = surface.foreign_wait(dispatch_id, now=now)
    if wait is None:  # a foreign-reported block is terminal: build the record from the surface reads
        claim = surface.claim_of(dispatch_id) or {}
        wait = {"state": "waiting-on-foreign", "dispatch_id": dispatch_id, "node_id": tid,
                "executor": envelope["executor"], "foreign_state": (result or {}).get("state", "blocked"),
                "offered_at": envelope["offered_at"], "claimed_by": claim.get("claimed_by"),
                "lease_expires_at": claim.get("expires_at"),
                "observed_at": now.isoformat().replace("+00:00", "Z")}
    blockers = (result or {}).get("blockers") or [
        f"waiting-on-foreign: {envelope['executor'].get('kind')}/{envelope['executor'].get('target')} state={wait['foreign_state']}"]
    wait["blockers"] = blockers
    store.set_notes(tid, foreign_wait=wait)
    ctx.emit("foreign.waiting", {"task_id": tid, "dispatch_id": dispatch_id,
                                 "foreign_state": wait["foreign_state"], "executor": envelope["executor"]})
    return _text({"task_id": tid, "state": "BLOCKED",
                  "summary_md": f"waiting on foreign executor ({envelope['executor'].get('kind')}) — state {wait['foreign_state']}",
                  "needs": blockers}), {"returncode": 0, "foreign_dispatch": dispatch_id}


LOOP_MAX_REPROMPTS_DEFAULT = 2  # SWARM_LOOP_MAX_REPROMPTS: corrections after a session that made too few registry calls


def run_guarded_session(store: TaskStore, task: dict, agent: dict, prompt: str, workspace: Path, args, ctx,
                        watch: "DispatchWatch") -> tuple[str, dict]:
    """One agent session, re-prompted in the same attempt while the tool-use gate is `on` and the session made fewer
    registry calls than the task owes (swarm.loop_guard). With the gate `off` this is exactly `run_agent_headless`.
    The lease watch is consulted before every turn, so a lost lease never starts another session."""
    mode = tool_usage.gate_mode()

    def run_turn(text: str) -> loop_guard.Turn:
        watch.check("", {})
        return loop_guard.Turn(*run_agent_headless(agent, text, workspace, args, on_session=watch.attach))

    if mode == "off":
        return tuple(run_turn(prompt))  # type: ignore[return-value]
    probe = UsageProbe(store, task, agent["id"])
    cfg = loop_guard.LoopConfig(
        mode=mode,
        needed=probe.needed,
        max_reprompts=_env_count("SWARM_LOOP_MAX_REPROMPTS", LOOP_MAX_REPROMPTS_DEFAULT),
        deadline_s=_env_seconds("SWARM_LOOP_DEADLINE_S", 2 * float(args.task_timeout)),
    )
    tid, agent_id = task["task_id"], agent["id"]
    outcome = loop_guard.drive(
        run_turn, prompt, cfg=cfg, have=probe.have, tools=probe.tools,
        on_reprompt=lambda payload: ctx.emit("loop.reprompt", {"task_id": tid, "agent": agent_id, **payload}),
        cancelled=lambda: watch.reason is not None or _STOPPING.is_set(),
    )
    if outcome.terminal not in (loop_guard.Terminal.COMPLETED, loop_guard.Terminal.TURN_ERROR) or outcome.reprompts:
        # a clean first turn is silent; every other ending is on the record
        ctx.emit("loop.terminal", {"task_id": tid, "agent": agent_id, **outcome.record()})
    return outcome.text, {**outcome.meta, "loop": outcome.record()}


def execute_one(store_path, task, agent, args, ctx, repo, leases=None, handoffs=None):
    """Dispatch one task to its agent and apply the result. With leases on, the dispatch is watched by the lease keeper
    and the task's lease is settled from its final state, whatever happened on the way (LEASE-07): only after the
    session's and the gate script's process groups are gone. With handoffs on, the task's dependency packets are written
    first and its assignment carries the context rebuilt from them (HAND-01/02)."""
    try:
        return _execute_one(store_path, task, agent, args, ctx, repo, leases, handoffs)
    finally:
        fleet = getattr(args, "_dataplane", None)
        try:
            if fleet is not None:
                with _open_store(store_path, args) as done:
                    row = done.get(task["task_id"])
                    note = str(row["notes_json"].get("feedback") or "") or last_failure(done, task["task_id"])
                fleet.attempt_ended(task["task_id"], agent["id"], row["state"], note)
        except Exception:  # noqa: BLE001 - the handover hook is additive; it must not lose the attempt outcome
            _LOG.warning("data plane handover hook failed", exc_info=True)
        finally:
            if leases is not None:
                leases.settle(task["task_id"])


def _fail_attempt(store: TaskStore, tid: str, attempt: int, token: str, reason: str) -> str:
    """FAIL the row only while it is still this dispatch's: same attempt and same random dispatch token (a peer's
    rework keeps the attempt but writes its own token). A row that moved on keeps its state, which is returned."""
    with store.transaction():
        row = store.get(tid)
        ours = row["attempt"] == attempt and row["notes_json"].get("running_token") == token
        if ours and S.FAILED in LEGAL_TRANSITIONS[S(row["state"])]:
            store.transition(tid, S.FAILED, reason=reason)
            return S.FAILED.value
        return str(row["state"])


def _clear_running(store: TaskStore, tid: str, attempt: int, token: str) -> None:
    """Clear the running mark only while it is the one this dispatch set (same attempt and token), never a peer's."""
    with store.transaction():
        row = store.get(tid)
        if row["attempt"] == attempt and row["notes_json"].get("running_token") == token:
            store.set_notes(tid, running=None, running_deadline=None, running_token=None)


def _execute_one(store_path, task, agent, args, ctx, repo, leases, handoffs):
    store = _open_store(store_path, args)  # sqlite: one connection per thread
    sdir = store.path.parent
    tid = task["task_id"]
    # Realm sandbox lane (W3): resolve BEFORE the claim. Inactive or unreachable => typed lane
    # failure before any claim, claim note, or session spawn: no host side effects, no retry
    # loop on policy; the FAILED row only re-enters resolution on the scheduler's ladder.
    _sandbox_binding: realm.SandboxBinding | None = None
    if realm.requirement_from_notes(task["notes_json"]) is not None:
        try:
            _sandbox_binding = realm.resolve_spawn_lane(
                task["notes_json"], transport=getattr(args, "sandbox_transport", None))
        except SwarmError as e:
            ctx.emit(
                "sandbox.refused", {"task_id": tid, "reason": str(e)[:500], **{k: v for k, v in e.details.items() if isinstance(v, str)}}
            )
            with store.transaction():
                row = store.get(tid)
                if (row["state"], row["attempt"]) != (task["state"], task["attempt"]) or row["notes_json"].get("running") is not None:
                    return tid, agent["id"], "SKIPPED"  # a peer runner has the row: it is not this one's to fail
                # reach FAILED legally (CREATED/VALIDATED/RETRY cannot enter FAILED directly)
                state = row["state"]
                if state == S.CREATED.value:
                    store.transition(tid, S.VALIDATED, reason=f"sandbox lane pre-check: {e}"[:500])
                    state = S.VALIDATED.value
                if state in (S.VALIDATED.value, S.RETRY.value):
                    store.transition(tid, S.PLANNED, reason=f"sandbox lane pre-check: {e}"[:500])
                store.transition(tid, S.FAILED, reason=str(e)[:500])
            return tid, agent["id"], "FAILED"
    # The claim and the running mark commit together, on the row as it is now: a PLANNED/RETRY task, or a rework
    # (IN_PROGRESS with no running mark). Anything else belongs to a peer runner or moved on, and is left alone.
    # A01 is the only writer of notes.dry_run: dry-run gate rows record and count only on flagged tasks,
    # and a real dispatch clears a flag left by an earlier dry-run
    # running_deadline is wall-clock time a later process can see. While it is in the future the task is live and
    # another run leaves it alone; once it passes with notes.running still set, the runner that held it is gone
    # (T-06-26) and recover_stranded fails it so the retry ladder can pick it up.
    # A gate task spends one task_timeout in the session and a second in run_gate_script. Its deadline covers both,
    # plus the grace. Every other task is one timeout plus the grace.
    # `running` is a wall-clock reading for deadlines only; the dispatch's identity is `running_token`, random per
    # dispatch and bound here, before every exit that fails or unmarks the row.
    started = time.time()
    token = secrets.token_hex(16)
    timeouts = 2 if task["notes_json"].get("gate") else 1
    with store.transaction():
        row = store.get(tid)
        rework = row["state"] == S.IN_PROGRESS.value and row["notes_json"].get("running") is None
        if not rework:
            if row["state"] not in (S.PLANNED.value, S.RETRY.value):
                return tid, agent["id"], "SKIPPED"
            store.transition(tid, S.CLAIMED, reason=f"awarded to {agent['id']}")
            store.transition(tid, S.IN_PROGRESS, reason="lease started")
        store.set_notes(
            tid,
            running=started,
            running_deadline=started + timeouts * args.task_timeout + RUNNING_DEADLINE_GRACE_S,
            running_token=token,
            dry_run=bool(args.dry_run),
            retry_after=None,
        )
        attempt = store.get(tid)["attempt"]
    # (attempt, running_token): the token is a str, not the old float start time. Its only reader is
    # Scheduler._internal_failure (`attempt, mark = task.get("claimed")`), which matches it against notes.running_token
    # (repo-wide, `task["claimed"]` is written only here; swarm/lease_contract.py and swarm/substrate_lease.py read
    # `"claimed"` from a lease reply dict, not from this task dict).
    task["claimed"] = (attempt, token)
    # E13 workbook-first dispatch enforcement: a workbook-bound task is dispatched only
    # against a digest-verified dispatch ticket, and its tools are released (claim state
    # ticketed -> tools-released) here, at claim time, before any session spawns. A ticket
    # refusal fails the task instead of dispatching it — no ticket, no dispatch.
    _fresh = store.get(tid)
    if _fresh["notes_json"].get("workbook_ref"):
        from swarm import workbook_dispatch as _wd

        try:
            _wd.issue_ticket(store, _fresh, agent_id=agent["id"])
            _wd.release_tools(store, store.get(tid))
        except SwarmError as e:
            ctx.emit("workbook.dispatch.refused", {"task_id": tid, "agent": agent["id"], "reason": str(e)[:500]})
            outcome = _fail_attempt(store, tid, attempt, token, str(e)[:500])
            _clear_running(store, tid, attempt, token)
            return tid, agent["id"], outcome
    _poll_child = None
    if _sandbox_binding is not None:
        # claim record gains sandbox provenance; the session-id event lets substrate S2 join graph -> Realm audit root
        # SW-4: the sandbox's worktree graph registers as a CHILD graph of the run graph —
        # the binding record carries the parent linkage (graph id when the substrate
        # binding resolves it, correlation id always) and the child's last observed state.
        _corr = task.get("correlation_id")
        _corr = _corr if isinstance(_corr, str) and _corr.strip() else None
        try:
            _parent_graph = substrate_tee.lookup_graph_id(_corr, root=repo) if _corr else None
        except Exception:  # noqa: BLE001 - an unresolved parent graph id is omitted, never invented
            _parent_graph = None
        _prior_binding = task["notes_json"].get("sandbox_binding") if isinstance(task.get("notes_json"), dict) else None
        _child_record = nested_graphs.child_binding_record(
            _sandbox_binding,
            parent_graph_id=_parent_graph,
            parent_correlation_id=_corr,
            child_state=_prior_binding.get("child_state") if isinstance(_prior_binding, dict) else None,
        )
        _child_tracker = nested_graphs.ChildGraphTracker()
        _child_tracker.seed(_child_record["child_graph_id"], _child_record.get("child_state"))

        def _poll_child() -> None:
            """One child-state observation (fail-open): classify, record, emit loop-backs."""
            try:
                _poll = realm.poll_lane_state(
                    _sandbox_binding.sandbox_id,
                    status_transport=getattr(args, "sandbox_status_transport", None),
                )
            except Exception:  # noqa: BLE001 - an unobservable child changes nothing
                return
            _event = _child_tracker.observe(
                _poll,
                task_id=tid,
                parent_graph_id=_parent_graph,
                parent_correlation_id=_corr,
                child_id=_child_record["child_graph_id"],
            )
            _state = _child_tracker.last(_child_record["child_graph_id"])
            if _state is not None and _state != _child_record.get("child_state"):
                _child_record["child_state"] = _state
                store.set_notes(tid, sandbox_binding=_child_record)
            if _event is not None:
                # literal type: the tee test resolves emit sites statically
                # (== nested_graphs.LOOPBACK_EVENT, pinned by test_nested_graphs)
                ctx.emit("graph.child_loopback", _event)

        store.set_notes(tid, sandbox_binding=_child_record)
        ctx.emit("sandbox.session", {"task_id": tid, "agent": agent["id"], **_child_record})
        _poll_child()
    # LEASE-06: the keeper watches the whole dispatch, from before the session spawns until its result is written, so
    # a lease lost (or a task moved on elsewhere) at any point stops the session or gate script and rejects the result
    watch = DispatchWatch()
    if leases is not None:
        leases.watch(tid, watch.stop)
    fleet = getattr(args, "_dataplane", None)
    if fleet is not None:
        fleet.watching(tid, watch)
    text, meta, raw_recorded = "", {}, False
    handle = current_run()  # the scheduler's RunHandle for this dispatch (None outside a scheduler)
    try:
        task = store.get(tid)
        workspace = repo
        if task["notes_json"].get("isolate") == "worktree" and not args.dry_run:
            # same-agent lanes edit disjoint paths; each gets a worktree so they do not share the index
            # a winning hedge leaves the task's branch checked out in its own worktree
            tree = Path(task["notes_json"].get("worktree") or sdir / "worktrees" / tid)
            workspace = prepare_slice_worktree(repo, tree, str(task["notes_json"].get("branch") or ""))
        context = ""
        if handoffs is not None:  # sent before the session starts, so its own context already holds them
            handoffs.dispatched(task, agent["id"])
            context = handoffs.context(tid, agent["id"])
        if fleet is not None:
            context += fleet.context(tid, agent["id"])
        prompt = assignment_prompt(
            store, task, agent, workspace, lease_s=leases.lease_s(tid) if leases is not None else None, handoffs=context
        )
        (sdir / "assignments").mkdir(parents=True, exist_ok=True)
        write_text_atomic(sdir / "assignments" / f"{tid}.a{task['attempt']}.md", prompt)
        if args.dry_run:
            if handle is not None:
                handle.started("dry-run")
            meta = dry_run_invocation(task, agent, repo, sdir, args)
            if task["notes_json"].get("gate"):
                run_gate_script(task, repo, sdir, dry_run=True, ownership_generation=getattr(args, "_ownership_generation", None))
            text = canned_result(task, agent)
        elif task["notes_json"].get("role") == "join":
            # the runner merges the lane branches; a model is not required for the join itself
            text, meta = join_result_text(repo, task), {"returncode": 0, "joined": True}
            if handle is not None:
                handle.started("join")
        elif isinstance(task["notes_json"].get("executor"), dict):
            # SW-5: the task names a foreign executor; dispatch across the
            # boundary and fold the foreign result into the normal flow.
            if handle is not None:
                handle.started("foreign")
            text, meta = _run_foreign_dispatch(store, task, prompt, sdir, args, ctx, watch)
        else:
            watch.check(text, meta)  # lost before the session spawned: it never starts
            text, meta = run_guarded_session(store, task, agent, prompt, workspace, args, ctx, watch)
        write_evidence(sdir, tid, task["attempt"], text or "")
        result, err = None, None
        try:
            result = validate_result(parse_result(text), task_id=tid)
        except SwarmError as e:
            err = e
        if meta.get("yield_error"):  # D-02: an error yield is E-CONTRACT, whatever json the text carries (WR-02)
            result, err = None, SwarmError(ErrorCode.E_CONTRACT, f"agent yielded an error: {meta['yield_error']}"[:500], task_id=tid)
        elif meta.get("is_error") or meta.get("returncode"):
            result, err = None, SwarmError(ErrorCode.E_CONTRACT, f"agent session reported error (rc={meta.get('returncode')})", task_id=tid)
        if err is not None and not meta.get("yield_error") and not args.dry_run and (meta.get("is_error") or meta.get("returncode")):
            # backpressure (7): a failed session whose output reports a provider rate limit or overload is E-CAPACITY,
            # transient, and tells the scheduler to shrink its parallelism. A session that finished cleanly is never
            # read for the marker: a task about rate limiting would trip it.
            hit = detect_rate_limit(f"{meta.get('stderr') or ''}\n{(text or '')[-2000:]}")
            if hit is not None:
                if handle is not None:
                    handle.rate_limited = hit
                result, err = (
                    None,
                    SwarmError(
                        ErrorCode.E_CAPACITY, "provider rate limit or overload" + (f" (retry after {hit:g}s)" if hit else ""), task_id=tid
                    ),
                )
        if meta.get("extension_error"):  # T-06-06: an unguarded session's result is never applied, nor its gate recorded
            # E-POLICY is permanent: is_transient never schedules a re-dispatch, so the session is not run again unguarded
            msg = (f"guard extension failed to load; the session was stopped before it could act: {meta['extension_error']}")[:500]
            result, err = None, SwarmError(ErrorCode.E_POLICY, msg, task_id=tid)
        # CR-04: record a gate only for a session that completed and asked to finish it — a crashed, errored or
        # BLOCKED/FAILED gate session gets no script run, so its targets keep the gate absent
        if (
            not args.dry_run
            and task["notes_json"].get("gate")
            and result is not None
            and result["state"] == S.IN_REVIEW.value
            and not meta.get("is_error")
            and not meta.get("returncode")
        ):
            # WR-12: the key-holding runner, not the agent, records this gate — once per dispatch, still leased
            run_gate_script(
                task,
                repo,
                sdir,
                dry_run=False,
                timeout=args.task_timeout,
                per_target_findings=gate_findings_file(task, text, sdir, ctx.emit),
                on_process=watch.attach,
                ownership_generation=getattr(args, "_ownership_generation", None),
            )
        ctx.emit("task.result.raw", {"task_id": tid, "agent": agent["id"], "meta": meta})
        store.set_notes(tid, meta=meta)
        raw_recorded = True
        with watch.applying(text, meta):
            if result is None:
                outcome = reject(store, tid, attempt=task["attempt"], reason=str(err), mode="headless", emit=ctx.emit)
            else:
                outcome = apply_result(store, task, agent_id=agent["id"], result=result, meta=meta, emit=ctx.emit, mode="headless")
    except AgentTimeout as e:
        # WR-04: keep what the session wrote before its process group was killed
        write_evidence(sdir, tid, task["attempt"], e.text or "")
        ctx.emit("task.result.raw", {"task_id": tid, "agent": agent["id"], "meta": e.meta})
        store.set_notes(tid, meta=e.meta)
        outcome = _fail_attempt(store, tid, attempt, token, "E-TIMEOUT: task_timeout exceeded")
    except LeaseStopped as e:
        # LEASE-06: the substrate says another session (or nobody) holds the node, or the task moved on elsewhere, so
        # this result is never applied, whether the stop came during the session, the gate script or before the write
        text, meta = e.text or text, {**meta, **e.meta}
        write_evidence(sdir, tid, task["attempt"], text or "")
        if not raw_recorded:
            ctx.emit("task.result.raw", {"task_id": tid, "agent": agent["id"], "meta": meta})
        store.set_notes(tid, meta=meta)
        state = store.get(tid)["state"]
        # only a stop the hedge asked for: a lost lease found first stands, whatever the hedge finished (LEASE-06)
        win = fleet.take_hedge(tid) if fleet is not None and e.reason.startswith("hedge: ") else None
        if win is not None and state == S.IN_PROGRESS.value:
            # the hedge attempt finished first and stopped this one: its result is the task's, from its own branch
            write_evidence(sdir, tid, task["attempt"], win.text)
            with store.transaction():
                adopt_branch(store, task, win.branch, win.worktree)
                store.set_notes(tid, meta=win.meta, attempt_id=win.attempt_id)
                outcome = apply_result(store, task, agent_id=agent["id"], result=win.result, meta=win.meta,
                                       emit=ctx.emit, mode="headless")
        elif state in substrate_lease.LET_GO:  # moved on in another process (CANCELLED): that transition stands
            outcome = state
        else:
            outcome = _fail_attempt(store, tid, attempt, token, e.reason[:500])
    except subprocess.TimeoutExpired:
        outcome = _fail_attempt(store, tid, attempt, token, "E-TIMEOUT: task_timeout exceeded")
    except SwarmError as e:
        outcome = _fail_attempt(store, tid, attempt, token, str(e)[:500])
    finally:
        if leases is not None:
            leases.watch(tid, None)
        _clear_running(store, tid, attempt, token)
    # X2 hindsight write-back: the ONE unit-close call site. Builds + offers the lane lesson
    # fail-open — memory down, a skipped offer and any error only record notes["hindsight"].
    try:
        _close_task = store.get(tid)
    except Exception:  # noqa: BLE001 - fall back to the in-hand row; the offer itself is armored
        _close_task = task
    try:
        offer_hindsight_at_close(store, _close_task, outcome, result=locals().get("result"), emit=getattr(ctx, "emit", None))
    except Exception:  # noqa: BLE001 - hindsight never gates unit close
        pass
    # SW-4: close-out child observation — a loop-back across the lane's execution
    # (or since the previous dispatch) is declared at the parent before returning.
    if _poll_child is not None:
        try:
            _poll_child()
        except Exception:  # noqa: BLE001 - child observation never gates unit close
            pass
    return tid, agent["id"], outcome


def hedge_session(store_path: Path, args, ctx) -> dataplane_runner.RunSession:
    """A second attempt at a stalled task in its own worktree (CF-SWARM-16). It writes no task state: the primary's
    thread applies its result if it wins."""
    def run_one(task: dict, agent: dict, workspace: Path, watch) -> tuple[str, dict, dict | None]:
        with _open_store(store_path, args) as store:
            prompt = assignment_prompt(store, task, agent, workspace)
            text, meta = run_guarded_session(store, task, agent, prompt, workspace, args, ctx, watch)
        if meta.get("is_error") or meta.get("returncode") or meta.get("yield_error") or meta.get("extension_error"):
            return text, meta, None
        try:
            return text, meta, validate_result(parse_result(text), task_id=task["task_id"])
        except SwarmError:
            return text, meta, None

    return run_one


def lease_bridge(args, store_path: Path, corr: str, repo: Path, ctx):
    """The run's substrate leases (ADR 0001 S2), or None: --dry-run never touches the substrate, and off means off."""
    if args.dry_run or not substrate_client.enabled():
        return None
    try:
        return substrate_lease.LeaseBridge(store_path, corr, root=repo, emit=ctx.emit)
    except ValueError as e:  # SWARM_REPLICA or SWARM_LEASE_TTL_S: refused at start, not at every claim
        raise SwarmError(ErrorCode.E_INPUT, str(e)) from e


def handoff_bridge(store_path: Path, corr: str, repo: Path, ctx, leases):
    """The run's handoff packets (ADR 0001 S2 criteria 7-9), on exactly when its leases are: never on --dry-run, off
    means off."""
    if leases is None:
        return None
    return substrate_handoff.HandoffBridge(store_path, corr, root=repo, emit=ctx.emit, env=leases.env, leases=leases)


def _running_mark(notes: dict, key: str):
    """A wall-clock mark written by set_notes, or None. Bool is an int and is never a timestamp."""
    value = notes.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _expired_running(notes: dict, now: float, stale_s: float) -> tuple[float, float | None] | None:
    """`(running, deadline)` when that mark is stranded at `now`, else None.

    A `running_deadline` still in the future is a live session. A legacy row with `running` and no deadline is
    stranded only once the mark is `stale_s` old. A cleared running mark is not stranded."""
    running = _running_mark(notes, "running")
    if running is None:
        return None
    deadline = _running_mark(notes, "running_deadline")
    if deadline is not None:
        if deadline > now:
            return None
    elif now - running < stale_s:
        return None
    return running, deadline


def recover_stranded(store: TaskStore, corr: str, *, now: float | None = None, stale_s: float = STRANDED_STALE_S, emit=None) -> list[str]:
    """Fail IN_PROGRESS tasks whose runner died before it could clear notes.running (T-06-26).

    A task with `running_deadline` still in the future is a live session and is left alone. A legacy row that has
    `running` but no deadline is stranded only once that mark is `stale_s` old (6 h), so a long session started by a
    runner from before this field existed is not failed on the next kick. Anything else in IN_PROGRESS — rework, which
    has no running mark — is not this function's business. The FAILED row is retryable: dispatchable's ladder applies
    on this same run when attempts remain.

    The list is a candidate set. Fail and clear `running` / `running_deadline` in one transaction, and only after a
    re-read still shows that same IN_PROGRESS attempt with the deadline (or the legacy stale mark) still expired.
    A peer that already moved the row — FAILED, RETRY, a new attempt, a future deadline, a cleared running mark — is
    skipped. A SwarmError from the transition skips that row and does not abort the run."""
    now = time.time() if now is None else now
    recovered: list[str] = []
    def recover(task: dict) -> None:
        if _expired_running(task["notes_json"], now, stale_s) is None:
            return
        tid = task["task_id"]
        attempt = task["attempt"]
        try:
            with store.transaction():
                current = store.get(tid)
                expired = _expired_running(current["notes_json"], now, stale_s)
                if current["state"] != S.IN_PROGRESS.value or current["attempt"] != attempt or expired is None:
                    return
                running, deadline = expired
                store.transition(tid, S.FAILED, reason="E-TIMEOUT: stranded, the runner left it IN_PROGRESS past its deadline")
                store.set_notes(tid, running=None, running_deadline=None, running_token=None)
        except SwarmError:
            return
        if emit is not None:
            emit("task.stranded", {"task_id": tid, "running": running, "running_deadline": deadline})
        recovered.append(tid)

    kernel.each(recover, store.list(correlation_id=corr, state=S.IN_PROGRESS.value))
    return recovered


def _extension_failed(store: TaskStore, tid: str) -> bool:
    meta = store.get(tid)["notes_json"].get("meta") or {}
    return bool(isinstance(meta, dict) and meta.get("extension_error"))


# ---------------------------------------------------------------------------------------------------------------------
# Scheduler (DESIGN D5, 4.4-4.6, 7): a persistent pool refilled as sessions finish, one Telemetry per run, a monitor
# thread for heartbeats and stall detection, a cooperative cancel flag, AIMD backpressure and claim-aware batches.
# ---------------------------------------------------------------------------------------------------------------------
_LOG = logging.getLogger("swarm.run")
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
SCHEDULERS = ("continuous", "rounds")
SCHEDULER_DEFAULT_ENGINE = "python"  # GSD_ENGINE unset or empty; only the separately approved S7 change flips it to "rust"
CANCEL_GRACE_DEFAULT_S = 10.0
SHUTDOWN_BUDGET_DEFAULT_S = 15.0  # the supervisor's SIGTERM -> SIGKILL window (hooks/autonomous_run.py default)
KILL_GRACE_S = 5.0  # SIGTERM -> SIGKILL between the runner and its session groups at the end of a cancel
KILL_SETTLE_S = 3.0  # what SIGKILL, the reaping of the sessions and the final records need after the kill window
WAIT_TICK_S = 0.25  # how often the loop looks at the cancel flag and the clock while sessions run
INTERNAL_FAILURE_LIMIT = 3  # a task whose worker raised this often is left alone for the rest of the run
SKIPPED_REPORT_MAX = 64  # entries of `skipped` in one scheduler tick


def _env_seconds(name: str, default: float) -> float:
    """A non-negative number of seconds from the environment (0 included); a malformed value is refused, naming the variable.
    The parse is swarm.limiter.env_seconds: NaN marks a value it does not take."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = env_seconds(name, math.nan, zero_ok=True)
    if math.isnan(value):
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a number of seconds >= 0, got {raw!r}")
    return value


FAIL_STREAK_DEFAULT = 3  # SWARM_FAIL_STREAK: consecutive failures of distinct tasks that trip the circuit (0 = off)


def _env_count(name: str, default: int) -> int:
    """A non-negative whole number from the environment; a malformed value is refused, naming the variable."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        value = -1
    if value < 0:
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a whole number >= 0, got {raw!r}")
    return value


def scheduler_mode() -> str:
    """`continuous` (default) or `rounds`, the documented per-round-barrier fallback (SWARM_SCHEDULER)."""
    mode = (os.environ.get("SWARM_SCHEDULER") or "").strip().lower() or "continuous"
    if mode not in SCHEDULERS:
        raise SwarmError(ErrorCode.E_INPUT, f"SWARM_SCHEDULER must be one of {list(SCHEDULERS)}, got {mode!r}")
    return mode


def scheduler_engine() -> str:
    """The engine this run executes on: `python`, the Scheduler, or `rust`, the native loop composed around that Scheduler.

    GSD_ENGINE unset or empty takes SCHEDULER_DEFAULT_ENGINE; `python` and `rust` are themselves; any other value is E-INPUT and
    is not echoed. SWARM_PURE_PYTHON=1 forces python and wins over rust, with one warning on stderr."""
    if os.environ.get("SWARM_PURE_PYTHON") == "1":
        if os.environ.get("GSD_ENGINE") == "rust":
            _LOG.warning("SWARM_PURE_PYTHON=1 forces the python scheduler; GSD_ENGINE=rust is not used")
        return "python"
    requested = os.environ.get("GSD_ENGINE", "") or SCHEDULER_DEFAULT_ENGINE
    if requested not in ("python", "rust"):
        raise SwarmError(ErrorCode.E_INPUT, "GSD_ENGINE must be 'python' or 'rust'")
    return requested


def _native_scheduler() -> tuple[Callable[..., dict], Callable[[], object]]:
    """`(run_scheduler, NativeCleanupFence)` of the loaded extension. The rust engine fails closed: an extension that cannot be
    imported, or that lacks either name, refuses the run with E-DEP before anything is claimed, and Python never runs instead."""
    try:
        native = importlib.import_module("swarm._native")
    except ImportError as err:
        raise SwarmError(ErrorCode.E_DEP, f"GSD_ENGINE=rust needs the native scheduler extension swarm._native: {err}") from err
    run_native = getattr(native, "run_scheduler", None)
    fence = getattr(native, "NativeCleanupFence", None)
    if not callable(run_native) or not callable(fence):
        raise SwarmError(ErrorCode.E_DEP, "GSD_ENGINE=rust needs run_scheduler and NativeCleanupFence in swarm._native")
    return run_native, fence


def _native_execution(sched: Scheduler, native: tuple[Callable[..., dict], Callable[[], object]]):
    """The native loop composed around the active controller, bound to this runner's helpers and the settings read now."""
    from swarm.limiter import _env_cooldown, _retry_cap_s
    from swarm.retry import DEFAULT_BASE_S, DEFAULT_CAP_S
    from swarm.rust_scheduler import RunnerHelpers, RunSettings, RustScheduler

    run_native, fence = native
    helpers = RunnerHelpers(
        dispatchable=dispatchable,
        resolve_agent=resolve_agent,
        extension_failed=_extension_failed,
        kill_sessions=kill_sessions,
        write_cancel_flag=write_cancel_flag,
        safe=_safe,
    )
    settings = RunSettings(
        cooldown_s=_env_cooldown(),
        retry_cap_s=_retry_cap_s(),
        backoff_base_s=env_seconds("SWARM_RETRY_BASE_S", DEFAULT_BASE_S),
        backoff_cap_s=env_seconds("SWARM_RETRY_CAP_S", DEFAULT_CAP_S),
        wait_tick_s=WAIT_TICK_S,
        internal_failure_limit=INTERNAL_FAILURE_LIMIT,
        kill_grace_s=KILL_GRACE_S,
        kill_settle_s=KILL_SETTLE_S,
    )
    return RustScheduler(sched, helpers=helpers, settings=settings, run_native=run_native, fence_factory=fence, limiter=sched.limiter)


def resolve_agent(task: dict) -> dict:
    """The manifest agent a task is dispatched to; KeyError/IndexError when none matches."""
    return get_agent(task["agent_id"]) if task["agent_id"] else by_capability(task["capability"])[0]


def order_ready(ready: list[dict]) -> list[dict]:
    """Dispatch order: priority (P0 first), then DAG depth, then creation time. Stable for ties."""
    return sorted(
        ready, key=lambda t: (PRIORITY_RANK.get(t.get("priority"), PRIORITY_RANK["P2"]), t.get("dag_depth") or 0, t.get("created_at") or 0)
    )


def _safe(fn, *args, **kwargs):
    """Telemetry is a display projection: a failure in it is logged and never breaks a dispatch."""
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        _LOG.warning("telemetry call %s failed", getattr(fn, "__name__", fn), exc_info=True)
        return None


def _error_code(reason: str | None) -> str | None:
    match = re.match(r"\s*(E-[A-Z]+)\b", reason or "")
    return match.group(1) if match else None


def last_failure(store: TaskStore, tid: str) -> str:
    """The reason of the task's most recent FAILED transition, '' when it never failed."""
    reasons = [h["reason"] or "" for h in store.history(tid) if h["to_state"] == S.FAILED.value]
    return reasons[-1] if reasons else ""


# ---- cooperative cancel (4): a flag the sessions can see, a grace, then the process-group kill ---------------------
class CancelRequest:
    """One run's cancel state. The first request (a signal or the swarm timeout) fixes the reason; a signal that
    arrives while a cancel is under way means `force`: skip the grace and kill now."""

    def __init__(self) -> None:
        self.event = threading.Event()
        self.force = threading.Event()
        self.reason: str | None = None
        self.signum: int | None = None
        self.at: float | None = None  # time.monotonic() of the first request: the shutdown budget runs from here
        self._lock = threading.Lock()
        self._nested_signum: int | None = None  # signum of a signal that found _lock held: the outer request applies it

    @property
    def exit_signum(self) -> int | None:
        """The signal whose exit status the run reports: the request's own signal, else one that re-entered it."""
        return self.signum if self.signum is not None else self._nested_signum

    def request(self, reason: str, signum: int | None = None) -> bool:
        # A signal handler runs on the main thread, possibly inside this method while that thread holds _lock. A signal
        # caller therefore never blocks: if the lock is already held, a cancel is under way and the signal forces it; its
        # signum waits in _nested_signum for that cancel to apply, so the signal's exit status survives.
        if signum is None:
            self._lock.acquire()
        elif not self._lock.acquire(blocking=False):
            self._nested_signum = signum
            self.force.set()
            return False
        try:
            if self.event.is_set():
                if signum is not None:
                    self.force.set()
                    if self.signum is None:  # a signal that lands after the cancel ended still sets the exit status
                        self.signum = signum
                return False
            self.reason, self.signum, self.at = reason, signum, time.monotonic()
            if self.signum is None:  # a signal that re-entered this request while it ran supplies the exit status
                self.signum = self._nested_signum
            # D-02 (residual): force.set() and event.set() take Condition locks. A signal that interrupts this thread while it
            # holds one of them deadlocks if its handler sets the same flag. Accepted residual.
            self.event.set()
            return True
        finally:
            if self.signum is None:  # a nested signal that landed after the body applied _nested_signum
                self.signum = self._nested_signum
            self._lock.release()


def _cancel_flag_path(sdir: Path, corr: str) -> Path:
    """The flag of one correlation id. '', '.' and '..' resolve to a directory, not a flag: refused (E-INPUT)."""
    if corr in ("", ".", ".."):
        raise SwarmError(ErrorCode.E_INPUT, f"correlation id {corr!r} cannot name a cancel flag")
    return cancel_flag_path(sdir, corr)


def write_cancel_flag(sdir: Path, corr: str, reason: str, grace_s: float) -> Path:
    """`<swarm_dir>/cancel/<correlation_id>` = {requested_wall, reason, grace_s}, atomic. Sessions poll it (the shared
    cancel-check tool); the runner waits `grace_s` for them to finish before it kills their process groups."""
    path = _cancel_flag_path(sdir, corr)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps({"requested_wall": time.time(), "reason": reason, "grace_s": grace_s}))
    return path


def clear_cancel_flag(sdir: Path, corr: str) -> None:
    _cancel_flag_path(sdir, corr).unlink(missing_ok=True)


# ---- one run's handle: what the worker thread reports to Telemetry and back to the scheduler -------------------------
class RunHandle:
    """The scheduler's view of one dispatch. The worker (and the session's stdout pump) report progress through it;
    `rate_limited` carries a provider rate-limit hit (seconds to wait, 0.0 for a bare marker) back to the loop."""

    def __init__(self, tel: Telemetry, run_id: str, task_id: str, agent: str, sid: str, budget_s: float):
        self.tel, self.run_id, self.task_id, self.agent, self.sid = tel, run_id, task_id, agent, sid
        self.budget_s = budget_s
        self.streams = False  # the runtime reports tool activity (omp --mode json); the others report elapsed only
        self.rate_limited: float | None = None
        self.submitted_at = time.monotonic()  # AIMD: a hit from a run older than the last decrease is the same burst
        self._started = threading.Event()
        self._acquired = False
        self._lock = threading.Lock()

    @property
    def is_started(self) -> bool:
        return self._started.is_set()

    def slot_acquired(self) -> None:
        """queued -> starting once; later calls are no-ops."""
        with self._lock:
            if self._acquired or self._started.is_set():
                return
            self._acquired = True
        _safe(self.tel.transition, self.run_id, RunEvent.SLOT_ACQUIRED)

    def started(self, runtime: str | None) -> None:
        """queued/starting -> running once; later calls are no-ops."""
        with self._lock:
            if self._started.is_set():
                return
            self._started.set()
        _safe(self.tel.run_started, self.run_id, sid=self.sid or None, runtime=runtime, budget_max_wall_s=self.budget_s)

    def activity(self, **fields) -> None:
        _safe(self.tel.activity, self.run_id, **fields)

    def waiting(self, kind: str, **detail: str) -> None:
        """running -> waiting_<kind>: the run is held by another project."""
        _safe(self.tel.transition, self.run_id, f"await_{kind}", wait_kind=kind, wait_detail=detail or None)

    def resumed(self, kind: str) -> None:
        _safe(self.tel.transition, self.run_id, f"{kind}_resolved")


_RUN_LOCAL = threading.local()


def current_run() -> RunHandle | None:
    """The RunHandle of the dispatch running on this thread, if a scheduler set one."""
    return getattr(_RUN_LOCAL, "handle", None)


@contextmanager
def run_scope(handle: RunHandle | None):
    _RUN_LOCAL.handle = handle
    try:
        yield
    finally:
        _RUN_LOCAL.handle = None


class OmpActivity:
    """Incremental reader of an `omp -p --mode json` stdout stream (JSONL): `feed(text)` as it arrives, one `report`
    call per tool start or turn end, plus a throttled bare ping for any other event so a talking session is never
    `stalled`. Parsing here never replaces `omp_stream_text`, which still reads the whole stream at the end."""

    MAX_LINE = 1 << 20
    PING_EVERY_S = 0.5
    _ARG_KEYS = ("path", "file", "command", "pattern", "query", "url", "name")

    def __init__(self, report) -> None:
        self._report = report
        self._buf = ""
        self._last_ping = 0.0
        self.tool_calls = 0
        self.turns = 0
        self.tokens = 0

    def feed(self, chunk: str) -> None:
        *lines, self._buf = (self._buf + chunk).split("\n")
        if len(self._buf) > self.MAX_LINE:
            self._buf = ""  # a pathological line without a newline: drop it rather than grow
        kernel.each(lambda line: self._line(line.strip()), lines)

    def _line(self, line: str) -> None:
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        kind = ev.get("type")
        if kind == "tool_execution_start":
            name = str(ev.get("toolName") or "tool")
            self.tool_calls += 1
            self._report(tool=name, text=self._describe(name, ev), tool_calls=self.tool_calls)
        elif kind == "turn_end":
            self.turns += 1
            usage = (ev.get("message") or {}).get("usage") if isinstance(ev.get("message"), dict) else None
            if isinstance(usage, dict):
                total = usage.get("totalTokens")
                if not isinstance(total, (int, float)) or isinstance(total, bool):
                    total = sum(v for k in ("input", "output") if isinstance(v := usage.get(k), (int, float)))
                self.tokens += int(total)
            self._report(turns=self.turns, tokens=self.tokens)
        else:
            now = time.monotonic()
            if now - self._last_ping >= self.PING_EVERY_S:
                self._last_ping = now
                self._report()

    def _describe(self, name: str, ev: dict) -> str:
        intent = ev.get("intent")
        if isinstance(intent, str) and intent.strip():
            return f"{name}: {intent.strip()}"
        args = ev.get("args")
        if isinstance(args, dict):
            key = next((k for k in self._ARG_KEYS if isinstance(args.get(k), str) and args[k].strip()), None)
            if key is not None:
                return f"{name} {args[key].strip()}"
        return name


class RunBook:
    """Telemetry runs of one scheduler: maps (task, attempt) to a run id and registers each exactly once. A task that
    waits on dependencies is `waiting`, a ready one `queued`; the run ends through Telemetry.finish."""

    def __init__(self, tel: Telemetry) -> None:
        self.tel = tel
        self._state: dict[str, str] = {}  # run_id -> waiting | queued | open | done
        self._labels: dict[str, str] = {}

    @staticmethod
    def run_id(task: dict) -> tuple[str, int]:
        """`<task>.a<attempt>`; a rework of the same attempt (CHANGES_REQUESTED -> IN_PROGRESS) is `.r<n>`. A task not
        yet claimed will be claimed as attempt + 1."""
        tid, state = task["task_id"], task["state"]
        if state == S.IN_PROGRESS.value:
            attempt = max(int(task["attempt"]), 1)
            loops = int(task.get("rework_loops") or 0)
            return (f"{tid}.a{attempt}.r{loops}" if loops else f"{tid}.a{attempt}"), attempt
        attempt = int(task["attempt"]) + 1
        return f"{tid}.a{attempt}", attempt

    def label(self, task: dict) -> str:
        """The agent slug shown for a task ('?' when no agent matches)."""
        key = task["agent_id"] or task["capability"]
        if key not in self._labels:
            try:
                self._labels[key] = resolve_agent(task)["slug"]
            except (KeyError, IndexError):
                self._labels[key] = str(key or "?")
        return self._labels[key]

    def seen(self, task: dict, *, waiting: bool, queue_depth: int) -> str:
        run_id, attempt = self.run_id(task)
        state = self._state.get(run_id)
        if state is None:
            _safe(
                self.tel.run_queued,
                run_id,
                self.label(task),
                attempt=attempt,
                priority=task["priority"],
                deps=task["depends_on"],
                queue_depth=queue_depth,
                task_id=task["task_id"],
                waiting_on_deps=waiting,
            )
            self._state[run_id] = "waiting" if waiting else "queued"
        elif state == "waiting" and not waiting:
            # F-24: legacy WAITING has no direct deps_satisfied edge;
            # refine into WAITING_DEPENDENCY first, then resolve.
            _safe(self.tel.transition, run_id, "await_dependency", wait_kind="dependency")
            _safe(self.tel.transition, run_id, RunEvent.DEPS_SATISFIED)
            self._state[run_id] = "queued"
        return run_id

    def opened(self, run_id: str) -> None:
        self._state[run_id] = "open"

    def done(self, run_id: str) -> None:
        self._state[run_id] = "done"

    def count(self, state: str) -> int:
        return sum(1 for s in self._state.values() if s == state)

    def unsettled(self) -> list[str]:
        return [r for r, s in self._state.items() if s != "done"]


class Done(NamedTuple):
    """What a worker hands back: never raises, so one task's fault stays that task's. `error` is set only when the
    worker itself failed (an internal fault), not when the agent did."""

    task_id: str
    agent_id: str
    outcome: str
    error: str | None = None


class Inflight(NamedTuple):
    task: dict
    agent: dict
    sid: str
    run: RunHandle
    future: Future


class OpenRun(NamedTuple):
    """Registered dispatch and its optional setup failure; no worker has been submitted.

    `item.future` is passive (already resolved to `failure` on setup failure). Python
    `_submit` replaces it with the pool's Future only on successful submission.
    """

    item: Inflight
    failure: Done | None


class FinishedRun(NamedTuple):
    """Lifecycle result consumed by the engine's own completion decisions."""

    failed: bool
    reason: str


class Pass(NamedTuple):
    """One scheduling pass: dispatchable tasks seen, tasks submitted, lease waits, earliest backoff expiry (wall)."""

    ready: int
    submitted: int
    waiting: list[str]
    backoff_wall: float | None


class WorkerPool:
    """`max_workers` daemon threads running submitted callables: the part of ThreadPoolExecutor the scheduler uses.
    Daemon on purpose. ThreadPoolExecutor's threads are joined when the interpreter exits, so a worker still stuck in a
    session after the kill ("abandoned") would keep the finished runner alive; these never do.

    The queue is bounded (PR-5, design section B: no unbounded concurrency
    anywhere): at most `queue_bound` calls may wait for a worker — default
    16 per worker, a safety ceiling far above anything the Scheduler's
    slot-refill submits — and a submission past the bound is refused with a
    typed E-CAPACITY instead of queueing without limit. The Workpool
    runtime's tighter admission bound is enforced in swarm.workpool_runtime
    before a lane ever reaches this pool."""

    def __init__(self, max_workers: int, name: str, queue_bound: int | None = None) -> None:
        self._max = max(1, int(max_workers))
        self._name = name
        self.queue_bound = 16 * self._max if queue_bound is None else max(0, int(queue_bound))
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._idle = 0  # workers that finished a call and have not been handed another yet
        self._queued = 0  # calls submitted and not yet picked up by a worker
        self._closed = False
        self._lock = threading.Lock()

    def queued_count(self) -> int:
        """Calls waiting for a worker right now (the bounded queue's depth)."""
        with self._lock:
            return self._queued

    def submit(self, fn, *args) -> Future:
        future: Future = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("worker pool is shut down")
            if self._queued >= self.queue_bound:
                raise SwarmError(
                    ErrorCode.E_CAPACITY,
                    f"worker pool {self._name} queue bound {self.queue_bound} reached "
                    f"({self._queued} calls waiting); submission refused",
                )
            self._queued += 1
            self._queue.put((future, fn, args))
            if self._idle > 0:
                self._idle -= 1
            elif len(self._threads) < self._max:
                thread = threading.Thread(target=self._work, name=f"{self._name}-{len(self._threads)}", daemon=True)
                self._threads.append(thread)
                thread.start()
        return future

    def _work(self) -> None:
        def serve() -> bool | None:
            item = self._queue.get()
            if item is None:
                return True
            with self._lock:
                self._queued -= 1
            future, fn, args = item
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn(*args))
                except BaseException as exc:  # noqa: BLE001 - the caller reads it from the future
                    future.set_exception(exc)
            with self._lock:
                self._idle += 1
            return None

        kernel.unfold(serve)

    def shutdown(self, wait: bool = True) -> None:
        """Stop the workers once the queue is empty. `wait=False` drops calls not yet started and returns at once."""
        def drop_queued() -> bool | None:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return True
            if item is not None:
                self._queued -= 1
                item[0].cancel()
            return None

        with self._lock:
            first = not self._closed
            self._closed = True
            threads = list(self._threads)
            if not wait:
                kernel.unfold(drop_queued)
            if first:
                kernel.each(lambda _thread: self._queue.put(None), threads)
        if wait:
            kernel.each(lambda thread: thread.join(), threads)


def _host_admission_enabled() -> bool:
    """Host admission is opt-in only: exactly ``SWARM_HOST_ADMISSION=1`` (unset/0/other = off, no probe)."""
    return os.environ.get("SWARM_HOST_ADMISSION", "").strip() == "1"


def is_build_task(task: dict) -> bool:
    """Deterministic build classification for host admission (no I/O, no heuristics beyond these rules).

    A task is a build task when either:
    - any ``notes.claims`` pattern (string form, or ``{"pattern": ...}`` form) is ``crates`` or under
      ``crates/`` (i.e. it matches ``crates/**``), or its final path segment is ``Cargo.toml``/``Cargo.lock``; or
    - its ``capability`` or ``title`` (case-insensitive) contains ``cargo``, ``rust`` or ``build``.
    """
    notes = task.get("notes_json") or {}
    raw = notes.get("claims") if isinstance(notes, dict) else None
    if isinstance(raw, str):
        raw = [raw]
    def pattern_of(item) -> str | None:
        if isinstance(item, str):
            return item
        if isinstance(item, dict) and item.get("pattern"):
            return str(item["pattern"])
        if getattr(item, "pattern", None):
            return str(item.pattern)
        return None

    def is_cargo_path(pattern: str) -> bool:
        pat = re.sub(r"^(?:\./)+", "", pattern.replace("\\", "/").strip())
        return pat == "crates" or pat.startswith("crates/") or pat.rsplit("/", 1)[-1] in ("Cargo.toml", "Cargo.lock")

    entries = raw if isinstance(raw, (list, tuple)) else ()
    patterns = [found for item in entries if (found := pattern_of(item)) is not None]
    if any(is_cargo_path(pattern) for pattern in patterns):
        return True
    haystack = f"{task.get('capability') or ''} {task.get('title') or ''}".lower()
    return any(term in haystack for term in ("cargo", "rust", "build"))


class _LoopState(NamedTuple):
    """Scheduler.loop between turns."""

    need_pass: bool  # a scheduling pass is due
    idle: int  # passes that left ready tasks undispatched with nothing in flight since the last non-retry idle verdict


class Scheduler:
    """Runs a plan's tasks on a persistent pool. `barrier=False` (continuous, default): reconcile + dispatchable +
    select_batch run after every completion and refill free slots at once, so a slow task never holds back newly ready
    work. `barrier=True` (SWARM_SCHEDULER=rounds): the old per-round barrier, kept as the documented fallback.

    The global cap is the lifecycle manager's; the effective parallelism is that cap lowered by the AIMD limiter: a
    provider rate limit halves it, and so does a streak of `fail_streak` consecutive failures of distinct tasks (the
    circuit). One failed task never lowers it. ErrorHandler is kept for its spec/status and its other callers only."""

    def __init__(
        self,
        args,
        ctx,
        *,
        store: TaskStore,
        store_path: Path,
        repo: Path,
        corr: str,
        mgr,
        tel: Telemetry,
        leases,
        handoffs,
        cancel: CancelRequest,
        barrier: bool,
        sdir: Path,
        cancel_grace: float = CANCEL_GRACE_DEFAULT_S,
        shutdown_budget: float = SHUTDOWN_BUDGET_DEFAULT_S,
        fail_streak: int = FAIL_STREAK_DEFAULT,
        delegate=None,
    ) -> None:
        self.args, self.ctx, self.store, self.store_path = args, ctx, store, store_path
        self.repo, self.corr, self.mgr, self.tel, self.sdir = repo, corr, mgr, tel, sdir
        self.leases, self.handoffs, self.cancel, self.barrier = leases, handoffs, cancel, barrier
        self.limiter = AimdLimiter(mgr.max_concurrent)
        self.claims = make_claim_table()
        self.error_handler = ErrorHandler()
        self.book = RunBook(tel)
        self.inflight: dict[str, Inflight] = {}
        self.log: list[str] = []
        self.rounds = 0  # scheduling passes
        self.dispatched = 0
        self.closed = False  # no further passes: the run only drains what is in flight
        self.extension_down = False
        # Host admission (SWARM_HOST_ADMISSION=1 only): per-cycle refusal counts as
        # {reason_class: count, ..., "detail": last refused detail}; {} when off / nothing refused.
        self.host_admission_status: dict = {}
        self._host_admission_throttle = False
        self.once = bool(getattr(args, "once", False))
        self.max_rounds = max(1, int(getattr(args, "max_rounds", 50)))
        # continuous mode keeps `--max-rounds` meaningful: a round was a batch of at most max_parallel tasks
        self.budget = self.max_rounds * mgr.max_concurrent
        self.timeout_s = float(getattr(args, "swarm_timeout", 0) or 0)
        self.cancel_grace, self.shutdown_budget = cancel_grace, shutdown_budget
        self._last_decrease = 0.0  # time.monotonic() of the limiter's last rate-limit decrease (AIMD: once per burst)
        self.fail_streak = max(0, int(fail_streak))  # 0: the circuit is off
        self._streak: set[str] = set()  # distinct tasks that failed since the last success
        self._streak_tripped = False  # the current streak already halved the parallelism
        self.kill_reason = "E-TIMEOUT: runner shutdown"
        self._wake_wall: float | None = None
        self._internal: dict[str, int] = {}
        self.t0 = time.monotonic()
        self.pool: WorkerPool | None = None
        self._monitor_stop = threading.Event()
        self._monitor: threading.Thread | None = None
        # Optional gsd-server dispatch delegation (SWARM_SCHEDULER_DELEGATE=gsd-server): every submission
        # is admitted through the server before it is claimed; None keeps local-only dispatch.
        self.delegate = delegate

    def workpool_runtime(self, *, store_pool=None, queue_bound: int | None = None):
        """A WorkpoolRuntime sharing this scheduler's cap, AIMD limiter and
        Task Store (PR-5): pools formed over this run's correlation execute
        through the same WorkerPool surface and the same admission limiter
        as the scheduler's own dispatch, not a second set of limits. The
        import is local — swarm.workpool_runtime must never cycle back into
        the runner at module load."""
        from swarm.workpool_runtime import WorkpoolRuntime

        return WorkpoolRuntime(
            capacity=self.mgr.max_concurrent,
            limiter=self.limiter,
            store=self.store,
            pool=store_pool,
            queue_bound=queue_bound,
        )

    # ---- threads -----------------------------------------------------------------------------------------------
    def start(self) -> None:
        self.t0 = time.monotonic()
        self.pool = WorkerPool(self.mgr.max_concurrent, "swarm-run")
        self._start_monitor()

    def _start_monitor(self) -> None:
        """Start only this controller's monitor; allocate/submit no Python worker pool.

        `start` owns the Python pool and resets t0. A non-Python engine sets its run
        start time before calling this bound helper and retains abort/close ownership.
        """
        self._monitor = threading.Thread(target=self._watch, name="swarm-monitor", daemon=True)
        self._monitor.start()

    def close(self) -> None:
        """Stop the monitor, end the pool, and give every run that never finished a terminal record."""
        self._monitor_stop.set()
        if self._monitor is not None:
            self._monitor.join(timeout=5)
        if self.pool is not None:
            self.pool.shutdown(wait=not self.inflight)
        def release_abandoned(item: Inflight) -> None:  # abandoned after the kill: the lifecycle slot is not theirs any more
            if item.sid:
                self.mgr.release(item.sid)

        kernel.each(release_abandoned, list(self.inflight.values()))
        reason = self.cancel.reason
        outcome = "timeout" if reason == "swarm-timeout" else "cancelled"
        why = f"scheduler stopped ({reason})" if reason else "scheduler stopped before the run was dispatched"

        def settle_run(run_id: str) -> None:
            _safe(self.tel.finish, run_id, outcome, error=why)
            self.book.done(run_id)

        kernel.each(settle_run, self.book.unsettled())
        _safe(self.tel.flush_live, True)

    def abort(self) -> None:
        """An exception left the loop (or the process is being interrupted without a handler): end every session."""
        kill_sessions()

    def _watch(self) -> None:
        """Monitor thread: live.json at 1 Hz, heartbeats every SWARM_HEARTBEAT_S, stall detection, the swarm timeout.
        A runtime that streams no activity (claude, grok) is pinged while its process lives, so only a silent omp
        stream can read as stalled."""
        heartbeat_s = heartbeat_default()
        ping_s = max(0.05, self.tel.stall_after_s / 3.0)
        tick = max(0.05, min(WAIT_TICK_S, heartbeat_s / 2.0))
        last_beat = last_ping = time.monotonic()
        def monitor_tick() -> bool | None:
            nonlocal last_beat, last_ping
            if self._monitor_stop.wait(tick):
                return True
            now = time.monotonic()
            try:
                handles = [i.run for i in list(self.inflight.values()) if i.run.is_started]
                if now - last_ping >= ping_s:
                    last_ping = now
                    kernel.each(lambda handle: handle.activity(), (handle for handle in handles if not handle.streams))
                self.tel.stalled_runs()
                if now - last_beat >= heartbeat_s:
                    last_beat = now
                    kernel.each(lambda handle: self.tel.heartbeat(handle.run_id), handles)
                self.tel.flush_live()
                if self.timeout_s > 0 and now - self.t0 >= self.timeout_s:
                    self.cancel.request("swarm-timeout")
            except Exception:  # noqa: BLE001 - the monitor must outlive a telemetry fault
                _LOG.warning("swarm monitor tick failed", exc_info=True)
            return None

        kernel.unfold(monitor_tick)

    # ---- parallelism ---------------------------------------------------------------------------------------------
    def effective_parallel(self) -> int:
        cap = self.mgr.max_concurrent
        return max(1, min(cap, self.limiter.current(), self.error_handler.effective_parallel(cap)))

    def _apply_host_admission(self, ready: list[dict]) -> tuple[list[dict], dict[str, str]]:
        """One probe per scheduling cycle, only when ``SWARM_HOST_ADMISSION=1``.

        Returns ``(admitted, skipped)``: refused tasks are simply excluded (they stay ready — no
        lease/claim is taken for them here, no attempt/failure is marked, no state transition is made),
        ``skipped`` maps them to ``host-admission:<reason_class>`` for the scheduler tick, refusal counts
        by reason class land on ``self.host_admission_status`` and on the existing telemetry degraded
        channel, and any admitted throttled decision halves this cycle's effective parallelism via
        ``self._host_admission_throttle``. When the env flag is off this is a pure pass-through and
        ``probe_host`` is never called. Fail-open on probe/config errors (logged, nothing refused),
        mirroring ``probe_host``'s own never-raises contract. The import is local: ``swarm.host_admission``
        must never create an import cycle at module load.
        """
        self._host_admission_throttle = False
        if not _host_admission_enabled():
            self.host_admission_status = {}
            return ready, {}
        try:
            from swarm.host_admission import AdmissionConfig, evaluate, probe_host, queue_depth_by_reason

            config = AdmissionConfig.from_env()
            health = probe_host(config)
            decisions = [(t, evaluate(health, config, is_build=is_build_task(t))) for t in ready]
        except Exception:  # noqa: BLE001 - admission is fail-open: a broken probe must not stall the swarm
            _LOG.warning("host admission probe failed; admitting all tasks this cycle", exc_info=True)
            self.host_admission_status = {}
            return ready, {}
        refused = [(t, d) for t, d in decisions if not d.admit]
        try:
            counts = dict(queue_depth_by_reason([d for _t, d in decisions]))
        except Exception:  # noqa: BLE001 - fall back to counting the refused decisions directly
            counts = dict(Counter(d.reason_class for _t, d in refused if d.reason_class))
        status: dict = dict(counts)
        if refused:
            status["detail"] = refused[-1][1].detail
        self.host_admission_status = status
        self._host_admission_throttle = any(d.throttle and d.admit for _t, d in decisions)
        if refused:
            detail = "; ".join(f"{k}={v}" for k, v in counts.items()) or "refused"
            if status.get("detail"):
                detail = f"{detail}; {status['detail']}"
            _safe(self.tel.degraded, "host_admission", mode="host_admission", detail=detail)
            self.log.append(f"host admission: refused {len(refused)} task(s) this cycle: {detail}")
        elif not self._host_admission_throttle:
            _safe(self.tel.clear_degraded, "host_admission")
        admitted = [t for t, d in decisions if d.admit]
        skipped = {t["task_id"]: f"host-admission:{d.reason_class or 'refused'}" for t, d in refused}
        return admitted, skipped

    # ---- one scheduling pass -----------------------------------------------------------------------------------
    def _schedule(self) -> Pass:
        self.rounds += 1
        corr, store, ctx = self.corr, self.store, self.ctx
        # the original cancel event, passed explicitly to each helper below; a stop ends the pass before its next unit
        stop = self.cancel.event.is_set
        self.log += reconcile(store, corr, ctx.emit, leases=self.leases, handoffs=self.handoffs, stop_requested=stop)
        log_phase("reconcile", {"round": self.rounds}, source="A01@swarm_run", correlation_id=corr, root=self.repo)
        if self.handoffs is not None:
            self.handoffs.flush(stop_requested=stop)
        if stop():
            return Pass(0, 0, [], None)
        fleet = getattr(self.args, "_dataplane", None)
        if fleet is not None:
            fleet.tick()
        ready = dispatchable(store, corr, ctx.emit, handoffs=self.handoffs, skip=frozenset(self.inflight), stop_requested=stop)
        # Host admission (opt-in): probe once for this whole cycle and drop refused tasks before any
        # claim/lease is taken for them; off = `ready` unchanged and no probe call at all.
        admitted, admission_skipped = self._apply_host_admission(ready)
        now = time.time()
        skipped: dict[str, str] = dict(admission_skipped)
        eligible: list[dict] = []
        backoff_wall: float | None = None
        def classify(t: dict) -> None:
            nonlocal backoff_wall
            until = t["notes_json"].get("retry_after")
            if isinstance(until, (int, float)) and not isinstance(until, bool) and until > now:
                skipped[t["task_id"]] = f"backoff:{until - now:.1f}s"
                backoff_wall = until if backoff_wall is None else min(backoff_wall, until)
            elif self._internal.get(t["task_id"], 0) >= INTERNAL_FAILURE_LIMIT:
                skipped[t["task_id"]] = "internal-failure"
            else:
                eligible.append(t)

        kernel.each(classify, order_ready(admitted))
        # telemetry: every task of the plan has a run; those past their dependencies are queued
        tasks = store.list(correlation_id=corr)
        ready_ids = {t["task_id"] for t in ready}

        def register_run(t: dict) -> Pass | None:
            if stop():  # before each RunBook item: an unregistered task has no run, and close() settles the rest
                return Pass(len(ready), 0, [], None)
            if t["task_id"] in self.inflight:
                return None
            if t["task_id"] in ready_ids:
                self.book.seen(t, waiting=False, queue_depth=len(ready))
            elif t["state"] in (S.CREATED.value, S.VALIDATED.value, S.PLANNED.value, S.RETRY.value):
                self.book.seen(t, waiting=True, queue_depth=len(ready))
            return None

        stopped_pass = kernel.first(register_run, tasks)
        if stopped_pass is not None:
            return stopped_pass
        if stop():
            return Pass(len(ready), 0, [], None)
        eff = self.effective_parallel()
        if self._host_admission_throttle:  # an admitted throttled decision halves this cycle's parallelism
            eff = max(1, eff // 2)
        free = max(0, eff - len(self.inflight))
        if not self.barrier:  # `--max-rounds` is a total: never start more than what is left of it in one pass
            free = min(free, max(0, self.budget - self.dispatched))
        per_class = Counter(i.agent["id"] for i in self.inflight.values())
        batch, waiting = select_batch(
            store, eligible, free, self.leases, running=per_class, claims=self.claims, skipped=skipped, stop_requested=stop
        )
        if fleet is not None:
            refused = {t["task_id"]: (t, a, why) for t, a in batch if (why := fleet.admit(t, a["id"]))}
            if refused:
                self._release_unsubmitted([(t, a) for t, a, _why in refused.values()])
                skipped.update({tid: why for tid, (_t, _a, why) in refused.items()})
                batch = [(t, a) for t, a in batch if t["task_id"] not in refused]
                retry_at = now + dataplane_runner.SYNC_S  # the fleet frees capacity on its own time: wait, not spin
                backoff_wall = retry_at if backoff_wall is None else min(backoff_wall, retry_at)
        self.error_handler.detect_parallel(len(batch), self.mgr.max_concurrent)
        submitted = 0
        admitted: list[tuple[dict, dict]] = []
        if self.delegate is not None:
            pending = list(batch)

            def admit_next() -> bool | None:
                """Ask the server about the next pair; True once none is left or a stop ends the admissions."""
                if not pending:
                    return True
                t, a = pending[0]
                if stop():  # before each admission: an unadmitted pair is never started; it is given back below
                    return True
                try:
                    reason = scheduler_delegate.admit_dispatch(self.delegate, t, a)
                except BaseException:
                    # A fatal refusal (SwarmError: unreachable, unauthorized, malformed) or an unexpected failure (e.g.
                    # a malformed task): give back every pair not submitted, the admitted ones included.
                    self._release_unsubmitted(pending + admitted)
                    pending.clear()
                    admitted.clear()
                    raise
                pending.pop(0)
                if reason is not None:
                    skipped[t["task_id"]] = reason
                    self._release_unsubmitted([(t, a)])
                    self.ctx.emit(
                        "scheduler.delegate.refused",
                        {"task_id": t["task_id"], "agent": a["id"], "reason": reason},
                    )
                    return None
                admitted.append((t, a))
                return None

            try:
                kernel.unfold(admit_next)
            finally:
                if pending:
                    self._release_unsubmitted(pending)
        else:
            admitted = list(batch)

        def submit_next(t: dict, a: dict) -> bool | None:
            nonlocal submitted
            if stop():  # before each submission: a pair not yet admitted is never started; it is given back below
                return True
            self._submit(t, a)
            submitted += 1
            return None

        try:
            kernel.first_star(submit_next, admitted)
        finally:
            self._release_unsubmitted(admitted[submitted:])
        self._tick(len(ready), submitted, eff, free, skipped)
        self._wake_wall = backoff_wall
        return Pass(len(ready), submitted, waiting, backoff_wall)

    def _tick(self, ready: int, submitted: int, eff: int, free: int, skipped: dict) -> None:
        per_agent: dict[str, dict] = {}
        def tally(item: Inflight) -> None:
            slug = item.agent["slug"]
            row = per_agent.setdefault(slug, {"running": 0, "limit": max(1, int(item.agent.get("max_parallel") or 1))})
            row["running"] += 1

        kernel.each(tally, self.inflight.values())
        reported = dict(list(skipped.items())[:SKIPPED_REPORT_MAX])
        _safe(
            self.tel.scheduler_tick,
            round=self.rounds,
            ready=ready,
            running=len(self.inflight),
            queued=max(0, ready - submitted),
            waiting=self.book.count("waiting"),
            free_slots=max(0, free - submitted),
            max_parallel=self.mgr.max_concurrent,
            effective_parallel=eff,
            per_agent=per_agent,
            skipped=reported,
        )

    def _open_run(self, task: dict, agent: dict) -> OpenRun:
        """Register one dispatch on this controller, without submitting any worker.

        Owns RunBook opening, RunHandle/SID creation, immediate dispatch status,
        inflight insertion and the dispatched increment (including setup failure).
        The task/agent dicts and RunHandle are retained by identity. The Future is
        passive; a setup Exception is recorded once through _internal_failure,
        resolves that Future and releases an allocated SID before returning.
        As before, RunBook/RunHandle construction errors precede the setup guard.
        """
        tid = task["task_id"]
        corr, ctx, dry = self.corr, self.ctx, self.args.dry_run
        run_id = self.book.seen(task, waiting=False, queue_depth=0)
        self.book.opened(run_id)
        run = RunHandle(self.tel, run_id, tid, agent["slug"], "", float(task["budget"].get("max_wall_s") or self.args.task_timeout))
        future: Future = Future()
        failure: Done | None = None
        try:
            run.sid = sid = self.mgr.new_subagent_id(tid, root=ctx.root, correlation_id=corr)
            # immediate emit calls for spawn events, subagent IDs, real-time status to OMP
            stream_subagent_status(
                sid, "dispatching.immediate", task_id=tid, phase="concurrent", wave="wave1", corr=corr, root=ctx.root, dry_run=dry
            )
            emit_gsd_omp("launch.immediate", subagent_id=sid, task_id=tid, wave1="gsd-autonomous", corr=corr, root=ctx.root, dry_run=dry)
            emit_gsd_omp("consolidated", subagent_id=sid, task_id=tid, audit="spawn", wave="wave1", corr=corr, root=ctx.root, dry_run=dry)
        except Exception as exc:  # noqa: BLE001 - a dispatch that cannot even be queued fails that task only
            failure = self._internal_failure(task, agent, exc)
            future.set_result(failure)
            if run.sid:
                self.mgr.release(run.sid)
        item = Inflight(task, agent, run.sid, run, future)
        self.inflight[tid] = item
        self.dispatched += 1
        fleet = getattr(self.args, "_dataplane", None)
        if fleet is not None and failure is None:
            fleet.dispatched(task, agent["id"])
        return OpenRun(item, failure)

    def _submit(self, task: dict, agent: dict) -> None:
        opened = self._open_run(task, agent)
        if opened.failure is not None:
            return
        item = opened.item
        try:
            future = self.pool.submit(self._worker, task, agent, item.sid, item.run)
        except Exception as exc:  # noqa: BLE001 - preserve the failed-submission Future path
            future = item.future
            future.set_result(self._internal_failure(task, agent, exc))
            if item.sid:
                self.mgr.release(item.sid)
        self.inflight[task["task_id"]] = item._replace(future=future)

    def _skipped(self, tid: str, agent: dict) -> Done:
        """A dispatch the cancel stopped before its session started: its lease is settled by the task's real state (a
        HOLDING state keeps it), and the result is SKIPPED, which is not a failure."""
        if self.leases is not None:
            self.leases.settle(tid)
        return Done(tid, agent["id"], "SKIPPED")

    def _release_unsubmitted(self, pairs: list[tuple[dict, dict]]) -> None:
        """Selected pairs this pass did not admit: give back their claims and settle their leases by the task's real
        state. A pair already admitted (in `inflight`) is the worker's: its claims, lease and session are its own."""
        def give_back(t: dict, agent: dict) -> None:
            tid = t["task_id"]
            if tid in self.inflight:
                return
            self.claims.release(tid)
            if self.leases is not None:
                self.leases.settle(tid)
            fleet = getattr(self.args, "_dataplane", None)
            if fleet is not None:
                fleet.unsubmitted(tid, agent["id"])

        kernel.each_star(give_back, pairs)

    # ---- the worker (runs on a pool thread) ------------------------------------------------------------------------
    def _worker(self, task: dict, agent: dict, sid: str, run: RunHandle) -> Done:
        tid = task["task_id"]
        try:
            if self.cancel.event.is_set():  # cancelled between the pass and the pool picking this up: never starts
                return self._skipped(tid, agent)
            self.mgr.acquire(sid)
            if self.cancel.event.is_set():  # cancelled while waiting for a slot: the session never starts
                return self._skipped(tid, agent)
            run.slot_acquired()
            with run_scope(run):
                tid, aid, outcome = execute_one(self.store_path, task, agent, self.args, self.ctx, self.repo, self.leases, self.handoffs)
            return Done(tid, aid, outcome)
        except Exception as exc:  # noqa: BLE001 - worker isolation (5): this task fails, its siblings run on
            return self._internal_failure(task, agent, exc)
        finally:
            self.mgr.release(sid)  # every exit path, SKIPPED and a failed acquire included; release is idempotent

    def _internal_failure(self, task: dict, agent: dict, exc: Exception) -> Done:
        """A worker exception becomes a structured failure of that one task: E-INTERNAL (or the SwarmError's own code),
        recorded as the task's FAILED reason (a task not yet claimed is claimed first, so the failure counts as an
        attempt and the retry ladder ends in ESCALATED), and counted so a persistent fault cannot spin."""
        tid = task["task_id"]
        reason = str(exc)[:500] if isinstance(exc, SwarmError) else f"{ErrorCode.E_INTERNAL.value}: {type(exc).__name__}: {exc}"[:500]
        _LOG.warning("task %s worker failed: %s", tid, reason, exc_info=True)
        self._internal[tid] = self._internal.get(tid, 0) + 1
        outcome = S.FAILED.value
        store = None
        try:
            store = _open_store(self.store_path, getattr(self, "args", None))
            with store.transaction():
                row = store.get(tid)
                state = row["state"]
                attempt, mark = task.get("claimed") or (task["attempt"], None)
                notes = row["notes_json"]
                # A `running` mark without `running_token` is foreign too: it was written by a pre-upgrade runner (another
                # process), never by a dispatch of this one, which always writes both. Failing it here could fail that
                # runner's live session, so during a rolling upgrade such a row stays IN_PROGRESS until recover_stranded
                # fails it (deadline expired, or a legacy deadline-less mark STRANDED_STALE_S old).
                running_foreign = notes.get("running") is not None and (mark is None or notes.get("running_token") != mark)
                if row["attempt"] != attempt or running_foreign:
                    outcome = state  # a peer's claim or a newer attempt: not this worker's to fail or unmark
                else:
                    if state in (S.PLANNED.value, S.RETRY.value, S.BLOCKED.value):
                        store.transition(tid, S.CLAIMED, reason=f"claimed to record: {reason}"[:500])
                        state = S.CLAIMED.value
                    if state in (S.CLAIMED.value, S.IN_PROGRESS.value):
                        store.transition(tid, S.FAILED, reason=reason)
                    else:
                        outcome = state  # the row moved on in another process: its state stands
                    store.set_notes(tid, running=None, running_deadline=None, running_token=None)
        except Exception:  # noqa: BLE001 - the store itself is the fault: the failure is reported, not recorded
            _LOG.warning("task %s failure could not be recorded", tid, exc_info=True)
        finally:
            if store is not None:
                store.close()
        self.ctx.emit("task.result.rejected", {"task_id": tid, "mode": "headless", "reason": reason})
        if self.leases is not None:
            try:
                self.leases.settle(tid)
            except Exception:  # noqa: BLE001 - settling is best effort here; the keeper's own lease expiry backs it
                _LOG.warning("lease for %s could not be settled", tid, exc_info=True)
        return Done(tid, agent["id"], outcome, reason)

    # ---- completions (main thread) -------------------------------------------------------------------------------
    def _run_outcome(self, done: Done, reason: str) -> str:
        """The Telemetry outcome of a finished dispatch: ok | error | timeout | cancelled. A run that fails once a cancel
        was requested (or was killed by it) is the cancel's, not an error of its own."""
        if done.outcome in ("SKIPPED", S.CANCELLED.value):
            return "cancelled"
        if done.error is not None or done.outcome in (S.FAILED.value, S.BLOCKED.value, S.ESCALATED.value):
            if self.cancel.event.is_set() or "runner shutdown" in reason or "swarm timeout" in reason:
                return "timeout" if self.cancel.reason == "swarm-timeout" else "cancelled"
            return "timeout" if reason.startswith("E-TIMEOUT") else "error"
        return "ok"

    def _complete(self, future: Future) -> None:
        item = next(i for i in self.inflight.values() if i.future is future)
        tid, run = item.task["task_id"], item.run
        del self.inflight[tid]
        if item.sid:
            self.mgr.release(item.sid)  # the worker's own release is the normal path; this one is idempotent insurance
        self.claims.release(tid)
        crashed = future.exception()
        if crashed is not None:  # a BaseException that escaped the worker's own guard: still this task's failure only
            done = self._internal_failure(item.task, item.agent, crashed if isinstance(crashed, Exception) else RuntimeError(repr(crashed)))
        else:
            done = future.result()
        finished = self._finish_run(item, done)
        self._backpressure(run, finished.failed, item.task, finished.reason)
        if finished.failed and not self.cancel.event.is_set():
            self._schedule_retry(item.task, finished.reason, run.rate_limited)
        if _extension_failed(self.store, tid) and not self.extension_down:
            self.extension_down = True
            self.closed = True
            self.log.append("stopped: omp extension failed to load; no further sessions this run")

    def _finish_run(self, item: Inflight, done: Done) -> FinishedRun:
        """Finish lifecycle/telemetry/status/log only; make no engine decisions.

        The completion caller must remove inflight, release SID (idempotent), and
        release its engine's claims exactly once BEFORE calling this helper.
        Python _complete retains that order before resolving its Future, then
        consumes this result for AIMD, retry and extension checks in that order.
        Native callers pass their Done directly, not the passive Future's result;
        they own the equivalent pre-finish cleanup and native decisions. Neither
        this helper nor close submits work or settles leases (the worker does).
        """
        tid, run = item.task["task_id"], item.run
        aid, outcome = done.agent_id, done.outcome
        failed = done.error is not None or outcome == S.FAILED.value
        reason = (done.error or last_failure(self.store, tid)) if failed else ""
        fleet = getattr(self.args, "_dataplane", None)
        if fleet is not None:
            fleet.finished(tid, aid, outcome, reason)
        verdict = self._run_outcome(done, reason)
        if verdict == "ok":
            run.started(None)  # a stubbed or in-process session that never reported a spawn still ran
        else:
            run.slot_acquired()  # a run that failed before its slot was taken still goes queued -> starting -> end
        message = reason or (f"task ended {outcome}" if verdict == "error" else "")
        _safe(self.tel.finish, run.run_id, verdict, error_code=_error_code(message) if message else None, error=message or None)
        self.book.done(run.run_id)
        self.log.append(f"round {self.rounds}: {tid} [{aid}] sid={item.sid} → {outcome}")
        print(self.log[-1], file=sys.stderr, flush=True)
        stream_subagent_status(
            item.sid,
            outcome.lower(),
            task_id=tid,
            phase="result",
            wave="wave1",
            corr=self.corr,
            root=self.ctx.root,
            dry_run=self.args.dry_run,
        )
        emit_gsd_omp(
            "result.immediate",
            subagent_id=item.sid,
            task_id=tid,
            outcome=outcome,
            wave1="gsd-autonomous",
            corr=self.corr,
            root=self.ctx.root,
            dry_run=self.args.dry_run,
        )
        emit_gsd_omp(
            "consolidated",
            subagent_id=item.sid,
            task_id=tid,
            audit="result",
            outcome=outcome,
            corr=self.corr,
            root=self.ctx.root,
            dry_run=self.args.dry_run,
        )
        return FinishedRun(failed, reason)

    def _backpressure(self, run: RunHandle, failed: bool, task: dict, reason: str) -> None:
        """AIMD: a rate-limited session halves the effective parallelism (swarm.degraded) once per burst, a success adds
        one back once the cooldown has passed (and swarm.degraded is cleared when the cap is whole again). Any other
        failure is isolated: it leaves the parallelism alone (the retry ladder handles the task) unless it is the
        `fail_streak`-th consecutive failure of a distinct task with no success in between, which halves the
        parallelism once per streak through the same limiter. A rate-limited failure neither counts nor resets."""
        before = self.limiter.current()
        if run.rate_limited is not None:
            if run.submitted_at < self._last_decrease:
                # one provider burst hits every session that was already running: that is one decrease, not k
                self.log.append(f"rate limited at {task['task_id']}: same burst, effective parallelism stays {before}")
                return
            self.limiter.on_rate_limit(run.rate_limited or None)
            after = self.limiter.current()
            if after < before:
                self._last_decrease = time.monotonic()
            self.log.append(f"rate limited at {task['task_id']}: effective parallelism {before} → {after}")
            if after < before:
                _safe(self.tel.degraded, "rate_limited", mode="reduced_parallelism", detail=f"effective_parallel {before} -> {after}")
        elif failed:
            if self.fail_streak <= 0 or self.cancel.event.is_set():  # circuit off, or a shutdown killing sessions
                return
            self._streak.add(task["task_id"])
            if len(self._streak) < self.fail_streak or self._streak_tripped:
                return
            self._streak_tripped = True
            self.limiter.on_rate_limit(None)
            after = self.limiter.current()
            self.log.append(f"{len(self._streak)} failures in a row: effective parallelism {before} → {after}")
            if after < before:
                _safe(
                    self.tel.degraded,
                    "consecutive_failures",
                    mode="reduced_parallelism",
                    detail=f"{len(self._streak)} failures in a row; effective_parallel {before} -> {after}",
                )
        else:
            self._streak.clear()
            self._streak_tripped = False
            self.limiter.on_success()
            after = self.limiter.current()
            if after > before:
                self.log.append(f"rate limit cooled: effective parallelism {before} → {after}")
                if after >= self.mgr.max_concurrent:
                    _safe(self.tel.clear_degraded, "reduced_parallelism")

    def _schedule_retry(self, task: dict, reason: str, rate_hit: float | None) -> None:
        """A transient failure (swarm.retry.is_transient) waits `backoff_s` before its re-dispatch, via
        notes.retry_after (wall clock, so another process sees it); a provider Retry-After lengthens it, up to the cap."""
        current = self.store.get(task["task_id"])
        if current["attempt"] >= current["max_attempts"] or not is_transient(None, reason):
            return
        delay = backoff_s(max(1, int(current["attempt"])))
        if rate_hit:
            delay = max(delay, min(float(rate_hit), backoff_s(62, jitter=0)))  # 62 doublings: the configured cap
        if self.cancel.event.is_set():  # a cancel that landed during the jitter: no new retry note is admitted
            return
        self.store.set_notes(task["task_id"], retry_after=time.time() + delay)
        self.log.append(f"{task['task_id']}: transient failure, re-dispatch in {delay:.1f}s")

    # ---- the loop ----------------------------------------------------------------------------------------------
    def _wait(self, timeout: float = WAIT_TICK_S) -> set[Future]:
        futures = [i.future for i in self.inflight.values()]
        return futures_wait(futures, timeout=timeout, return_when=FIRST_COMPLETED).done if futures else set()

    def _idle(self, res: Pass) -> str:
        """Nothing is running and the pass submitted nothing: 'stop', 'sleep' (a retry is cooling down) or 'retry'."""
        store, corr = self.store, self.corr
        if res.ready == 0:
            remaining = [
                t for t in store.list(correlation_id=corr) if t["state"] not in (S.DONE.value, S.CANCELLED.value, S.ESCALATED.value)
            ]
            if remaining:
                self.log.append(f"stalled: {[(t['task_id'], t['state']) for t in remaining]}")
            return "stop"
        if res.backoff_wall is not None and not self.closed:
            return "sleep"
        if res.waiting:
            self.log.append(f"waiting on leases: {res.waiting}")
            return "stop"
        return "retry"

    def loop(self) -> None:
        def advance(state: _LoopState) -> _LoopState | kernel.Land[None]:
            """One turn of the control loop: drain on a cancel, make a scheduling pass if one is due, else collect."""
            need_pass, idle = state
            if self.cancel.event.is_set():
                self._cancel_drain()
                return kernel.Land(None)
            if need_pass and not self.closed and not (self.barrier and self.inflight):
                need_pass = False
                res = self._schedule()
                if self.cancel.event.is_set():  # a partial pass is not idle: no once/budget/idle verdict; drain once
                    self._cancel_drain()
                    return kernel.Land(None)
                if (
                    self.once
                    or self.extension_down
                    or (self.barrier and self.rounds >= self.max_rounds)
                    or (not self.barrier and self.dispatched >= self.budget)
                ):
                    self.closed = True
                if not self.inflight and res.submitted == 0:
                    verdict = self._idle(res)
                    idle = idle + 1 if verdict == "retry" else 0
                    if verdict == "stop" or idle >= INTERNAL_FAILURE_LIMIT:
                        if verdict == "retry":
                            self.log.append("stalled: ready tasks could not be dispatched")
                        return kernel.Land(None)
                    if verdict == "sleep":
                        self._sleep_until(res.backoff_wall)
                    return _LoopState(True, idle)
            if not self.inflight:
                if self.closed:
                    return kernel.Land(None)
                return _LoopState(True, idle)
            done = self._wait()
            kernel.each(self._complete, done)
            if done or (self._wake_wall is not None and time.time() >= self._wake_wall):
                need_pass = True
            return _LoopState(need_pass, idle)

        kernel.drive(advance, _LoopState(True, 0))

    def _sleep_until(self, wall: float | None) -> None:
        """Wait for a retry's backoff to pass, waking early on a cancel."""
        def nap() -> bool | None:
            if wall is not None and time.time() < wall and not self.cancel.event.is_set():
                time.sleep(min(WAIT_TICK_S, max(0.0, wall - time.time())))
                return None
            return True

        kernel.unfold(nap)

    def _cancel_drain(self) -> None:
        """4: write the cooperative flag, give sessions up to SWARM_CANCEL_GRACE_S to leave on their own, then kill the
        process groups (a second signal skips the grace). Nothing new is dispatched. The whole shutdown fits in
        `shutdown_budget` (the supervisor's SIGTERM -> SIGKILL window, counted from the request): the cooperative wait
        ends KILL_GRACE_S + KILL_SETTLE_S before it, so the kill always completes before the supervisor's own SIGKILL
        would orphan the sessions."""
        reason = self.cancel.reason or "cancelled"
        kill_grace = max(0.5, min(KILL_GRACE_S, float(STOP_GRACE_S), self.shutdown_budget - KILL_SETTLE_S))
        grace = max(0.0, min(self.cancel_grace, self.shutdown_budget - kill_grace - KILL_SETTLE_S))
        requested = self.cancel.at if self.cancel.at is not None else time.monotonic()
        self.kill_reason = "E-TIMEOUT: swarm timeout" if reason == "swarm-timeout" else "E-TIMEOUT: runner shutdown"
        capped = (
            f" (SWARM_CANCEL_GRACE_S {self.cancel_grace:g}s, shutdown budget {self.shutdown_budget:g}s)"
            if grace < self.cancel_grace
            else ""
        )
        self.log.append(f"cancelling: {reason}; {len(self.inflight)} session(s), grace {grace:g}s{capped}")
        _safe(self.tel.degraded, f"cancel requested: {reason}", mode="cancelling", detail=f"grace {grace:g}s")
        try:
            write_cancel_flag(self.sdir, self.corr, reason, grace)
        except OSError:
            _LOG.warning("cancel flag could not be written; sessions will only see the kill", exc_info=True)
        def drain(until: float, forced: Callable[[], bool]) -> None:
            """Complete what finishes until nothing is in flight, `until` (monotonic) passes, or `forced()`."""

            def collect() -> bool | None:
                if not (self.inflight and time.monotonic() < until and not forced()):
                    return True
                kernel.each(self._complete, self._wait())
                return None

            kernel.unfold(collect)

        drain(requested + grace, self.cancel.force.is_set)
        if self.inflight:
            kill_sessions(grace=kill_grace, reason=self.kill_reason)
            drain(time.monotonic() + kill_grace + KILL_SETTLE_S, lambda: False)
            if self.inflight:
                self.log.append(f"abandoned after kill: {sorted(self.inflight)}")


def non_negative_seconds(value, name: str) -> float:
    """A CLI duration >= 0 (0 = off)."""
    seconds = float(value or 0)
    if not seconds >= 0 or seconds == float("inf"):
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a number of seconds >= 0, got {value!r}")
    return seconds


def validate_signer_deny_policy(controller_env: dict[str, str]) -> None:
    """Refuse a malformed SWARM_SIGNER_DENY_PATHS before any claim. headless_command parses the policy again for each
    session; this is the controller's own up-front check, and it returns nothing."""
    signer_deny_metadata(controller_env)


def run(args, ctx) -> dict:
    from swarm.envelope import perform_signing_key_lifecycle

    repo = Path(args.repo).resolve()
    # A malformed deny-path policy is a controller configuration error. Refuse it here, before the lifecycle, leases or
    # any claim; per-task rejection would burn each task's attempts (headless_command re-checks it defensively).
    validate_signer_deny_policy(dict(os.environ))
    # the run's workspace: its keys, state and status writes are scoped to it, not to the cwd it started in
    ctx.root = repo
    key_state = perform_signing_key_lifecycle(root=ctx.root)
    message = key_state.get("message") or ""
    if message:
        _LOG.log(logging.INFO if key_state.get("status") == "full" else logging.WARNING, message)
        ctx.emit("signing.key.lifecycle", key_state)
    if key_state.get("status") == "blocked":
        raise SwarmError(ErrorCode.E_POLICY, message or "signing key lifecycle blocked")
    try:
        from swarm.state_store import get_swarm_state_store

        ss = get_swarm_state_store(root=ctx.root)
        ss.append_gsd_line("LOADING", root=ctx.root)
        ss.update("LOADING", corr=ctx.correlation_id, extra={"lifecycle": key_state.get("status")})
        ss.append_gsd_line("INITIALIZING", root=ctx.root)
        ss.update("INITIALIZING", corr=ctx.correlation_id)
        # drive more states via state store or emits, integrate with subagent lifecycle
        ss.append_gsd_line("RUNNING", root=ctx.root)
        ss.update("RUNNING", corr=ctx.correlation_id, extra={"wave": "wave1"})
    except Exception:
        _LOG.warning("swarm state store could not record the run start; the run goes on without it", exc_info=True)
    sdir = swarm_dir(repo, create=True)
    # one absolute state dir for this process and every child it spawns (D-10): a deliberate process-wide write that the
    # child sessions and gate scripts inherit
    os.environ["SWARM_DIR"] = str(sdir)
    store_path = sdir / "tasks.db"
    store = TaskStore(store_path)
    corr = ctx.correlation_id
    if corr is None:
        terminal = {"DONE", "CANCELLED", "ESCALATED"}
        live = sorted({t["correlation_id"] for t in store.list() if t["state"] not in terminal})
        if len(live) > 1:
            raise SwarmError(ErrorCode.E_INPUT, f"{len(live)} non-terminal plans {live}; pass --correlation-id")
        corr = live[0] if live else latest_correlation(repo)
    if not corr:
        raise SwarmError(ErrorCode.E_INPUT, "no plan found — run scripts/orch_plan.py first")
    ctx.correlation_id = corr
    if not store.list(correlation_id=corr):
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"no tasks for correlation {corr} in {store_path}; plan with orch_plan.py --repo <same repo> (or export one SWARM_DIR)",
        )
    ownership_generation = store.claim_ownership(correlation_id=corr, owner=f"runner:{os.getpid()}")
    store.bind_ownership(ownership_generation)
    setattr(args, "_ownership_generation", ownership_generation)
    mode = scheduler_mode()
    engine = scheduler_engine()
    delegated = os.environ.get(scheduler_delegate.ENV_FLAG, "").strip().lower() == "gsd-server"
    if engine == "rust" and (delegated or _host_admission_enabled()):
        # the native loop asks neither gsd-server nor the host probe before a dispatch: refuse, never bypass them
        raise SwarmError(
            ErrorCode.E_POLICY,
            f"GSD_ENGINE=rust does not implement {scheduler_delegate.ENV_FLAG}=gsd-server or SWARM_HOST_ADMISSION=1; "
            "use GSD_ENGINE=python or unset them",
        )
    if engine == "rust" and (dataplane_settings() or dataplane_record_state(store.conn, "CF-SWARM-14", corr) is not None):
        # nor does it ask for budget, routing or fleet admission, or tick the triggers
        raise SwarmError(
            ErrorCode.E_POLICY,
            "GSD_ENGINE=rust does not implement the data plane (SWARM_DATAPLANE_*) or a run budget; use GSD_ENGINE=python",
        )
    native = _native_scheduler() if engine == "rust" else None  # before any claim: an incomplete extension refuses here
    swarm_timeout = non_negative_seconds(getattr(args, "swarm_timeout", 0), "--swarm-timeout")
    args.swarm_timeout = swarm_timeout
    # read once, before anything is dispatched: a malformed value is an input error now, not a surprise at cancel time
    cancel_grace = _env_seconds("SWARM_CANCEL_GRACE_S", CANCEL_GRACE_DEFAULT_S)
    shutdown_budget = _env_seconds("SWARM_SHUTDOWN_BUDGET_S", SHUTDOWN_BUDGET_DEFAULT_S)
    fail_streak = _env_count("SWARM_FAIL_STREAK", FAIL_STREAK_DEFAULT)
    # logger unit integration (init phase) + paths spec + subagent lifecycle
    lp = logging_paths(repo)
    log_phase(
        "init",
        {"swarm_dir": str(sdir), "logging_paths": lp, "runtime": getattr(args, "runtime", None)},
        source="A01@swarm_run",
        correlation_id=corr,
        root=repo,
    )
    # the one lifecycle manager of this run: global cap = min(--max-parallel, SWARM_MAX_PARALLEL_CEILING) (D5)
    mgr = get_manager(
        resolve_max_parallel(getattr(args, "max_parallel", None)),
        root=ctx.root,
        overdue_after_s=args.task_timeout,
        dry_run=args.dry_run,
        correlation_id=corr,
    )
    emit_gsd_omp("init.immediate", corr=corr, root=ctx.root, wave1="gsd-autonomous", dry_run=args.dry_run)
    stream_subagent_status("runner-init", "ready", phase="init", wave="wave1", corr=corr, root=ctx.root, dry_run=args.dry_run)
    emit_gsd_omp("consolidated", audit="run.init", wave="wave1", corr=corr, root=ctx.root, dry_run=args.dry_run)
    args.runtime = resolve_runtime(args.runtime)  # once per run: auto cannot flip mid-run
    refused = unsupported_approval(args.runtime, args)
    if refused is not None:  # under rust the named refusals are E-POLICY; still before any claim, lease or dispatch
        refused_code, refused_message = refused
        raise SwarmError(ErrorCode.E_POLICY if engine == "rust" else refused_code, refused_message)
    if not args.dry_run:
        name = runtime_bin(args.runtime, args)
        binary = shutil.which(name)
        if not binary:
            raise SwarmError(ErrorCode.E_DEP, f"{name} not on PATH (--runtime {args.runtime}; use --dry-run to simulate)")
        # absolute: sessions spawn with cwd=repo (omp, grok) or ROOT (claude), where a relative path breaks (WR-05)
        binary = os.path.abspath(binary)
        setattr(args, f"{args.runtime}_bin", binary)
        if args.runtime == "claude":
            preflight_auth(binary)
    # before lease_bridge and any claim, including --dry-run (it signs task.assign)
    preflight_signing()
    # Scheduler delegation (SWARM_SCHEDULER_DELEGATE=gsd-server): resolve and verify the control plane
    # before any claim, lease or dispatch; a draining, degraded or unreachable server refuses here.
    delegate = scheduler_delegate.from_env()
    if delegate is not None:
        delegate.check_ready()
    setattr(args, "_server_delegate", delegate)
    tel = Telemetry(root=ctx.root, correlation_id=corr, tee=not args.dry_run)  # one per run: its correlation id
    leases = lease_bridge(args, store_path, corr, repo, ctx)
    handoffs = handoff_bridge(store_path, corr, repo, ctx, leases)
    log: list[str] = [f"scheduler_engine: {engine}"]
    if delegate is not None:
        log.append("scheduler_delegate: gsd-server")
    _witness_engine(engine)  # T-14.4-08: the gate's witness of the engine this child ran on (a no-op unless the gate set the file)
    cancel = CancelRequest()
    # T-06-12: SIGTERM/SIGHUP/SIGINT to the runner start a cooperative cancel (flag, grace, then the process-group
    # kill), then the previous handlers come back. WR-10: a signal inherited as ignored (nohup, a parent's SIG_IGN)
    # stays ignored.
    _STOPPING.clear()

    def _on_signal(signum, _frame) -> None:
        cancel.request(f"signal {signal.Signals(signum).name}", signum)

    sched = Scheduler(
        args,
        ctx,
        store=store,
        store_path=store_path,
        repo=repo,
        corr=corr,
        mgr=mgr,
        tel=tel,
        leases=leases,
        handoffs=handoffs,
        cancel=cancel,
        barrier=mode == "rounds",
        sdir=sdir,
        cancel_grace=cancel_grace,
        shutdown_budget=shutdown_budget,
        fail_streak=fail_streak,
        delegate=delegate,
    )
    fleet = None if args.dry_run else dataplane_runner.from_env(
        repo=repo, store_path=store_path, correlation_id=corr, task_timeout_s=args.task_timeout, runtime=args.runtime,
        run_session=hedge_session(store_path, args, ctx), new_watch=DispatchWatch)
    setattr(args, "_dataplane", fleet)
    # the native loop composed around this controller; None keeps the Python Scheduler's own start and loop
    rust = _native_execution(sched, native) if native is not None else None
    clear_cancel_flag(sdir, corr)  # a flag left by an earlier run of this plan must not cancel this one
    previous = (
        {s: signal.signal(s, _on_signal) for s in _FORWARDED if signal.getsignal(s) is not signal.SIG_IGN}
        if threading.current_thread() is threading.main_thread()
        else {}
    )
    try:
        if leases is not None:
            leases.resume()
            leases.start()
        if fleet is not None:
            fleet.start()
        if not args.dry_run:
            recovered = recover_stranded(store, corr, emit=ctx.emit)
            if recovered:
                log.append(f"recovered stranded: {recovered}")
        log.append(f"lifecycle_mgr: cap={mgr.max_concurrent} scheduler={mode}")
        # OMP gsd-autonomous: register for visibility and stream status
        mgr.register_omp(corr)
        emit_gsd_omp(
            "dispatch.start.immediate", corr=corr, root=ctx.root, max=mgr.max_concurrent, wave1="gsd-autonomous", dry_run=args.dry_run
        )
        stream_subagent_status("dispatch", "started", phase="wave1", corr=corr, root=ctx.root, dry_run=args.dry_run)
        emit_gsd_omp("consolidated", audit="dispatch.start", wave="wave1", corr=corr, root=ctx.root, dry_run=args.dry_run)
        log.append("error_handler_unit: " + sched.error_handler.spec()["version"])
        if rust is None:
            sched.start()
        try:
            if rust is None:
                sched.loop()
            else:
                rust.run()
        except BaseException:
            sched.abort()
            raise
        finally:
            sched.close()
    finally:
        kernel.each_star(
            lambda s, handler: signal.signal(s, signal.SIG_DFL if handler is None else handler), previous.items()
        )
        clear_cancel_flag(sdir, corr)
        if leases is not None:
            leases.close()
    log += sched.log
    # note: the outer finally was collapsed; original had reconcile after
    try:
        log += reconcile(store, corr, ctx.emit, leases=leases, handoffs=handoffs)
    finally:
        if handoffs is not None:  # the packets written so far reach the ledger even when the reconcile fails
            handoffs.flush()
    tasks = store.list(correlation_id=corr)
    counts: dict[str, int] = dict(Counter(t["state"] for t in tasks))
    complete = all(t["state"] in (S.DONE.value, S.CANCELLED.value) for t in tasks)
    if fleet is not None:
        log += [f"data plane {name}: {what}" for name, what in fleet.close(complete=complete).items()]
    escalated = [t["task_id"] for t in tasks if t["state"] == S.ESCALATED.value]
    if cancel.exit_signum is not None:  # the signal's exit status, once the sessions are gone and the records are final
        raise SystemExit(128 + cancel.exit_signum)
    return {
        "status": "ok" if complete else "fail",
        "correlation_id": corr,
        "rounds": sched.rounds,
        "scheduler": mode,
        "max_parallel": mgr.max_concurrent,
        "effective_parallel": sched.effective_parallel(),
        "cancelled": cancel.reason,
        "counts": counts,
        "escalated": escalated,
        "complete": complete,
        "log": log,
        "summary": f"correlation {corr}: {counts} complete={complete} escalated={escalated or 'none'}",
        "error_handler_spec": sched.error_handler.spec(),
        "error_handler_status": sched.error_handler.status(),
    }


def add_args(p):
    p.add_argument("--repo", default=".", help="codebase the agents work on")
    p.add_argument(
        "--max-parallel",
        type=int,
        default=None,
        help="global concurrent sessions (default SWARM_MAX_PARALLEL, else 4; at most "
        "SWARM_MAX_PARALLEL_CEILING, default 32); each agent's own max_parallel from agents.json "
        "still applies",
    )
    p.add_argument(
        "--max-rounds",
        type=int,
        default=50,
        help="bound on dispatches: max-rounds x max-parallel tasks (rounds scheduler: that many barrier rounds)",
    )
    p.add_argument("--once", action="store_true", help="single scheduling round")
    p.add_argument("--max-turns", type=int, default=40)
    p.add_argument("--task-timeout", type=int, default=1800)
    p.add_argument(
        "--swarm-timeout", type=float, default=0.0, help="seconds the whole run may last before it is cancelled like a signal (0 = off)"
    )
    p.add_argument(
        "--permission-mode",
        default="acceptEdits",
        choices=CLAUDE_PERMISSION_MODES,
        help="normal Claude permission mode; bypass modes are not supported",
    )
    p.add_argument("--approval-mode", default="write", choices=OMP_APPROVAL_MODES, help="normal OMP tool approval mode (default: write)")
    p.add_argument("--model", help="override model for all agents")
    p.add_argument("--claude-bin", default="claude")
    p.add_argument("--grok-bin", default="grok")
    p.add_argument("--omp-bin", default="omp")
    p.add_argument(
        "--runtime",
        choices=["auto", *RUNTIMES],
        default="auto",
        help="headless runner: claude -p --agent, omp -p --mode json, or auto (claude/grok; omp only when explicit or SWARM_RUNTIME=omp)",
    )
    p.add_argument(
        "--allowed-tools",
        default="Bash(python3:*),Bash(git diff:*),Bash(git log:*),Bash(git status:*),Bash(ls:*),Read,Grep,Glob",
        help="comma list passed to claude --allowedTools so headless agents can run their scripts unattended",
    )


if __name__ == "__main__":
    sys.exit(AgentScript("A01", "swarm_run", run, description=__doc__, add_args=add_args).main())
