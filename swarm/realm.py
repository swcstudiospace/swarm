"""Realm sandbox lanes: bind a swarm task to an active Realm sandbox, or fail closed (Enhancement W3).

Consume, never modify Realm (agent-realm). The brief names `RealmAcpTransport` /
`OpenShellProvider`, but those symbols do not exist; the real seams are:

- Realm MCP (`src/mcp/server.ts`): tools `exec`, `read`, `write`, `list`, `status`,
  `retry`, newline-delimited JSON-RPC over stdio. The `status` tool returns the
  lifecycle state.
- The `realm` CLI (`dist/src/cli/main.js`, `src/cli/main.ts`): `realm status` dials the
  control socket with method `status`. With no daemon it exits 0, prints
  `disconnected` on stdout and `realm status: daemon absent (REALM_NOT_ACTIVE)` on
  stderr (fail-open local report, OQ-P6-02).
- `runSandboxExec` (`src/runtime/session-execution.ts`): the in-Realm exec engine.
- `REALM_NOT_ACTIVE` (`src/core/policy.ts`): `MutationDenyCode` for non-active
  lifecycle states under fail-closed policy.

Fail-open by default: no sandbox requirement means host execution exactly as today.
Fail-closed only when a requirement is present: an inactive or unreachable Realm
raises `SwarmError(E_DEP, REALM_NOT_ACTIVE)`, and the runner records a typed lane
failure without claiming the task, writing claim notes, or spawning a session.

Spawn wiring (E3, P-SPE-20 Phase 5): `resolve_spawn_lane` is the one spawn-path
gate, called by both session spawn paths before any claim or spawn — the headless
runner (`scripts/swarm_run.py` `_execute_one`, before the claim) and the interactive
session spawn (`scripts/orch_assign.py`, before the signed assignment that authorises
the host `task` spawn is handed out). A sandbox-required task whose lane is inactive
is refused typed (`E_DEP, REALM_NOT_ACTIVE`) and stays unclaimed/unspawned on both
paths; an active lane's binding rides the claim/assignment record and the spawned
session executes its commands inside the sandbox through `exec_in_sandbox`.

Honest limit: a live end-to-end in-sandbox lane proof needs a Realm daemon plus
podman/OpenShell on the UAT host. Fixtures with an injectable transport prove the
contract. The live proof is UAT (E4), not a claim.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .errors import ErrorCode, SwarmError
from .continuum import kernel

#: Transport: resolve a requirement to a raw Realm answer, or raise `RealmUnavailable`.
Transport = Callable[["SandboxRequirement"], Mapping[str, Any]]
#: Exec transport: run `argv` (argv list, never a shell string) inside a sandbox.
ExecTransport = Callable[[str, Sequence[str]], Mapping[str, Any]]

_DEFAULT_TIMEOUT_S = 10.0

# States Realm reports for a session (src/core/policy.ts `State`), plus the CLI's local
# "disconnected" report when no daemon answers.
_KNOWN_STATES = frozenset({"active", "unbound", "connecting", "stopping", "error", "disconnected", "stopped"})


class RealmUnavailable(Exception):
    """No Realm daemon reachable, or its answer could not be read."""


@dataclass(frozen=True)
class SandboxRequirement:
    """A task wants to run in this Realm sandbox."""

    project: str
    profile: str = "default"

    @classmethod
    def from_notes(cls, notes: Mapping[str, Any] | None) -> "SandboxRequirement | None":
        """`notes['sandbox'] = {project, profile}` -> requirement, or None when absent."""
        raw = (notes or {}).get("sandbox")
        if not isinstance(raw, dict):
            return None
        project = raw.get("project")
        if not isinstance(project, str) or not project.strip():
            return None
        profile = raw.get("profile")
        return cls(project=project.strip(), profile=profile.strip() if isinstance(profile, str) and profile.strip() else "default")

    def to_dict(self) -> dict[str, str]:
        return {"project": self.project, "profile": self.profile}


@dataclass(frozen=True)
class SandboxBinding:
    """A resolved, active sandbox."""

    sandbox_id: str
    state: str
    project: str
    profile: str
    session_id: str | None = None

    def to_record(self) -> dict[str, Any]:
        """`notes['sandbox_binding']`: the claim record's sandbox provenance."""
        record: dict[str, Any] = {
            "sandbox_id": self.sandbox_id, "state": self.state,
            "project": self.project, "profile": self.profile,
        }
        if self.session_id:
            record["session_id"] = self.session_id
        return record


_STATE_REPLY = re.compile(rf"(?:state\s*:\s*)?({'|'.join(sorted(_KNOWN_STATES))})")


def _parse_status(stdout: str) -> Mapping[str, Any]:
    """Best-effort parse of `realm status` stdout into a raw answer dict.

    The CLI prints the daemon's `status` reply; without a daemon it prints
    `disconnected`. A reply that is not JSON must be exactly a known state word (or `state: <word>`):
    matching inside prose would read `inactive` as `active`.
    """
    text = (stdout or "").strip()
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    word = _STATE_REPLY.fullmatch(text.lower())
    if word:
        return {"state": word.group(1)}
    if not text:
        raise RealmUnavailable("empty realm status reply")
    raise RealmUnavailable(f"unparseable realm status reply: {text[:120]!r}")


def _first_str(answer: Mapping[str, Any], *keys: str) -> str | None:
    return next((value.strip() for value in map(answer.get, keys) if isinstance(value, str) and value.strip()), None)


def _answer_state(answer: Mapping[str, Any]) -> str | None:
    """The lifecycle state in a Realm status answer, flat or nested.

    The live CLI's `realm status` reply nests the state at `snapshot.state`
    (with `sessionId` flat at the top level); fixture and MCP answers carry
    it flat. Both shapes are the daemon's answer — a reader that only looks
    flat reads every live lane as `unknown` and refuses it (found by the E4
    live proof, 2026-12-19: the active sandbox was refused REALM_NOT_ACTIVE
    state=unknown through the default transport).
    """
    state = _first_str(answer, "state", "lifecycle", "status")
    if state:
        return state
    snapshot = answer.get("snapshot")
    if isinstance(snapshot, Mapping):
        return _first_str(snapshot, "state", "lifecycle", "status")
    return None


def default_transport(requirement: SandboxRequirement, *, binary: str | None = None,
                      timeout: float = _DEFAULT_TIMEOUT_S, workspace: str | None = None) -> dict[str, Any]:
    """Probe Realm state through its CLI: `realm status` as an argv list (never a shell).

    The binary is `REALM_BIN` when set, else `realm` on PATH. A missing binary, a
    non-zero exit, a timeout, or an unparseable reply raises `RealmUnavailable`.
    """
    program = binary or os.environ.get("REALM_BIN") or "realm"
    argv = [program, "status"]
    if workspace:
        argv += ["--workspace", workspace]
    try:
        proc = subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RealmUnavailable(f"realm status probe failed: {e}") from e
    if proc.returncode != 0:
        raise RealmUnavailable(f"realm status exited {proc.returncode}: {(proc.stderr or '')[:200]}")
    answer = dict(_parse_status(proc.stdout))
    if not answer.get("state") and "disconnected" in (proc.stdout or "").lower():
        answer["state"] = "disconnected"
    return answer


class Resolver:
    """Resolve a `SandboxRequirement` against an injectable transport.

    An active answer yields a `SandboxBinding`; any other state (or a
    `RealmUnavailable`) raises `SwarmError(E_DEP, REALM_NOT_ACTIVE: ...)` with the
    sandbox state attached in `details`. No requirement, no call: the runner only
    builds a Resolver when notes carry a requirement.
    """

    def __init__(self, transport: Transport | None = None) -> None:
        self._transport: Transport = transport or default_transport

    def resolve(self, requirement: SandboxRequirement) -> SandboxBinding:
        try:
            answer = self._transport(requirement)
        except RealmUnavailable as e:
            sandbox_id = requirement.project
            raise SwarmError(ErrorCode.E_DEP,
                             f"REALM_NOT_ACTIVE: sandbox {sandbox_id} unreachable ({e})",
                             sandbox_id=sandbox_id, state="unreachable", project=requirement.project,
                             profile=requirement.profile) from e
        if not isinstance(answer, Mapping):
            raise SwarmError(ErrorCode.E_DEP, "REALM_NOT_ACTIVE: sandbox returned no usable answer",
                             sandbox_id=requirement.project, state="unknown",
                             project=requirement.project, profile=requirement.profile)
        state = _answer_state(answer) or "unknown"
        sandbox_id = _first_str(answer, "sandbox_id", "sandboxId", "id", "name") or requirement.project
        if state != "active":
            raise SwarmError(ErrorCode.E_DEP,
                             f"REALM_NOT_ACTIVE: sandbox {sandbox_id} is {state}",
                             sandbox_id=sandbox_id, state=state,
                             project=requirement.project, profile=requirement.profile)
        return SandboxBinding(sandbox_id=sandbox_id, state=state, project=requirement.project,
                              profile=requirement.profile,
                              session_id=_first_str(answer, "session_id", "sessionId", "session"))


def requirement_from_notes(notes: Mapping[str, Any] | None) -> SandboxRequirement | None:
    """`notes['sandbox']` -> requirement, or None (no requirement: resolver never called)."""
    return SandboxRequirement.from_notes(notes)


def resolve_spawn_lane(notes: Mapping[str, Any] | None, *,
                       transport: Transport | None = None) -> SandboxBinding | None:
    """The spawn-path gate (E3): resolve a task's sandbox lane before spawn.

    Both session spawn paths call this before any claim or spawn: the headless
    runner (before the claim) and the interactive spawn (before the assignment
    is handed out). No requirement -> None and the transport is never called
    (host execution exactly as today). A requirement resolves through the
    injectable transport: active -> the `SandboxBinding` the spawned session
    executes under; inactive or unreachable -> `SwarmError(E_DEP,
    REALM_NOT_ACTIVE)` and the caller must refuse the spawn, leaving the task
    unclaimed/unspawned — never silently run unsandboxed.
    """
    requirement = requirement_from_notes(notes)
    if requirement is None:
        return None
    return Resolver(transport=transport).resolve(requirement)


def _mcp_is_not_active(reply: Mapping[str, Any] | None) -> bool:
    """True when an MCP reply is the retryable REALM_NOT_ACTIVE refusal."""
    if not isinstance(reply, Mapping):
        return False
    result = reply.get("result")
    if not isinstance(result, Mapping):
        return False
    structured = result.get("structuredContent")
    if isinstance(structured, Mapping) and structured.get("code") == "REALM_NOT_ACTIVE":
        return True
    return any(isinstance(part, Mapping) and "REALM_NOT_ACTIVE" in str(part.get("text", ""))
               for part in result.get("content") or [])


def _realm_mcp_exec(binary: str | None, sandbox_id: str, argv: Sequence[str], timeout: float) -> dict[str, Any]:
    """Default exec: one `tools/call` (`exec`, argv form) over a held, labelled `realm mcp` stdio session.

    The live daemon (Realm PR #379) only serves an attach that boots with a
    `--host` label and settles: `status` answers REALM_NOT_ACTIVE (retryable)
    for the first seconds while the driver attaches, then the client is
    verified. So: spawn `realm mcp --host <label>` (label from
    `REALM_MCP_HOST`, default `muse-ssh`; `--workspace` from `REALM_WORKSPACE`
    when set), initialize, send `notifications/initialized`, then poll
    `status` on the SAME connection until the refusal clears before sending
    the exec call. The pre-E4 form (unlabelled, no initialized notification,
    no settle poll, protocol 2024-11-05) was refused REALM_NOT_ACTIVE by the
    live daemon every time (E4 live proof, 2026-12-19).
    """
    import select

    program = binary or os.environ.get("REALM_BIN") or "realm"
    command = [program, "mcp"]
    host = (os.environ.get("REALM_MCP_HOST") or "muse-ssh").strip()
    if host:
        command += ["--host", host]
    workspace = (os.environ.get("REALM_WORKSPACE") or "").strip()
    if workspace:
        command += ["--workspace", workspace]
    try:
        proc = subprocess.Popen(command, shell=False, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as e:
        raise RealmUnavailable(f"realm mcp spawn failed: {e}") from e
    deadline = time.monotonic() + timeout
    replies: dict[Any, Any] = {}
    buf = ""

    def _store_reply(line: str) -> None:
        try:
            msg = json.loads(line.strip())
        except ValueError:  # blank or non-JSON noise on the stream
            return
        if isinstance(msg, dict) and "id" in msg:
            replies[msg["id"]] = msg

    def _pump(wait_s: float) -> None:
        nonlocal buf
        if proc.stdout is None:
            return
        ready, _, _ = select.select([proc.stdout], [], [], max(0.0, wait_s))
        if not ready:
            return
        chunk = os.read(proc.stdout.fileno(), 65536).decode("utf-8", "replace")
        if not chunk:
            return
        *lines, buf = (buf + chunk).split("\n")
        kernel.each(_store_reply, lines)

    def _send(obj: Mapping[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def _wait_for(request_id: int, limit: float) -> Mapping[str, Any] | None:
        def pump_until_replied() -> kernel.Land[Mapping[str, Any] | None] | None:
            if request_id in replies or time.monotonic() >= limit:
                reply = replies.get(request_id)
                return kernel.Land(reply if isinstance(reply, Mapping) else None)
            _pump(min(1.0, max(0.0, limit - time.monotonic())))
            return None

        return kernel.unfold(pump_until_replied).value

    try:
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                          "clientInfo": {"name": "swarm-realm-lane", "version": "1"}}})
        if _wait_for(1, deadline) is None:
            raise RealmUnavailable("realm mcp exec: no initialize reply")
        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def settle(poll_id: int) -> int | kernel.Land[None]:
            if time.monotonic() >= deadline:
                return kernel.Land(None)
            _send({"jsonrpc": "2.0", "id": poll_id, "method": "tools/call",
                   "params": {"name": "status", "arguments": {}}})
            reply = _wait_for(poll_id, min(deadline, time.monotonic() + 20.0))
            if not _mcp_is_not_active(reply):
                return kernel.Land(None)
            time.sleep(1.0)
            return poll_id + 1

        kernel.drive(settle, 100)
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": "exec", "arguments": {"argv": list(argv)}}})
        reply = _wait_for(2, deadline)
        if reply is None:
            raise RealmUnavailable("realm mcp exec: no reply")
        return dict(reply)
    except (OSError, ValueError) as e:
        raise RealmUnavailable(f"realm mcp exec failed: {e}") from e
    finally:
        try:
            proc.kill()
        except OSError:
            pass


def exec_in_sandbox(sandbox_id: str, argv: Sequence[str], *, exec_transport: ExecTransport | None = None,
                    timeout: float = _DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    """Run `argv` inside `sandbox_id`: the lane's exec surface for spawned sessions.

    `argv` is a list, run directly through Realm's MCP `exec` tool (argv form) — never
    through a host shell. `exec_transport` is injectable for tests; the default speaks
    newline JSON-RPC to `realm mcp`. Failure raises `SwarmError(E_DEP, REALM_NOT_ACTIVE:)`.
    """
    if not argv or not all(isinstance(a, str) for a in argv):
        raise SwarmError(ErrorCode.E_INPUT, "exec_in_sandbox: argv must be a non-empty list of strings",
                         sandbox_id=sandbox_id)
    transport = exec_transport or (lambda sid, args: _realm_mcp_exec(None, sid, args, timeout))
    try:
        return dict(transport(sandbox_id, list(argv)))
    except RealmUnavailable as e:
        raise SwarmError(ErrorCode.E_DEP, f"REALM_NOT_ACTIVE: sandbox {sandbox_id} exec failed ({e})",
                         sandbox_id=sandbox_id, state="unreachable") from e

# --- X8 Realm state interop (Swarm-side dialect, versioned) ---------------------------
#
# Realm R1 publishes no mapping table, so the dialect lives Swarm-side, versioned by
# `X8MAPPING_VERSION`, until Realm publishes its own. Every Realm worktree GraphState
# named by the brief plus every session lifecycle state in `_KNOWN_STATES` maps to a
# lane-record state. An unmapped (or missing, or unreachable) state records as
# `unknown` with the raw Realm state attached — never silently dropped. The
# whole-table fixture in `tests/test_realm_states.py` fails on any unmapped state.
# Wait-kind wiring (`realm` kind, WAITING -> RUNNING on resolve) lives with X8Wait
# (lifecycle.py); this module only names the kind and the candidate reason.

#: X8 dialect version. Bump only with a plan-decision entry; fixtures pin this.
X8MAPPING_VERSION = 1

#: Every Realm worktree GraphState the X8 brief names.
REALM_GRAPH_STATES = frozenset({
    "queued", "running", "waiting", "reconciling",
    "conflicted", "paused", "failed", "completed",
})

#: Lane-record value for a Realm state with no mapping: recorded, never dropped.
LANE_UNKNOWN = "unknown"

#: Wait-kind name and candidate reason for conflicted/reconciling lanes. Names only:
#: wait-kind wiring lives with X8Wait; this module never imports lifecycle.py.
WAIT_REALM_KIND = "realm"
WAITING_ON_REALM = "waiting-on-realm"

#: Realm state -> lane-record state, versioned by `X8MAPPING_VERSION`. GraphStates keep
#: their progress meaning (`reconciling`/`conflicted`/`paused` all read as `waiting`;
#: the first two additionally raise waiting-on-realm candidacy). Lifecycle states
#: project onto the closest lane record; `disconnected` (no daemon answer) is
#: explicitly unknown, never dropped.
REALM_STATE_TO_LANE: dict[str, str] = {
    # worktree GraphStates
    "queued": "queued",
    "running": "running",
    "waiting": "waiting",
    "reconciling": "waiting",
    "conflicted": "waiting",
    "paused": "waiting",
    "failed": "failed",
    "completed": "completed",
    # session lifecycle states (src/core/policy.ts `State` + CLI `disconnected`)
    "active": "running",
    "connecting": "starting",
    "stopping": "handing_off",
    "unbound": "queued",
    "error": "failed",
    "stopped": "cancelled",
    "disconnected": LANE_UNKNOWN,
}

#: GraphStates that surface as waiting-on-realm candidacy (raw state attached).
REALM_WAITING_STATES = frozenset({"reconciling", "conflicted"})

#: Status transport: given a sandbox id, return its raw Realm status answer
#: (read-only). Mirror of `Transport`: tests inject a fixture; the default reads
#: `realm status` as an argv list, never a shell string.
StatusTransport = Callable[[str], Mapping[str, Any]]


def _raw_realm_state(answer: Mapping[str, Any]) -> str | None:
    """GraphState keys first (the X8 seam), then the lifecycle keys `Resolver` reads."""
    return _first_str(answer, "graph_state", "graphState", "worktree_state",
                      "worktreeState") or _answer_state(answer)


def map_realm_state(raw_state: str | None) -> str:
    """Map one raw Realm state to its lane-record state; unmapped -> `unknown`."""
    key = (raw_state or "").strip().lower()
    if not key:
        return LANE_UNKNOWN
    return REALM_STATE_TO_LANE.get(key, LANE_UNKNOWN)


def default_status_transport(sandbox_id: str, *, binary: str | None = None,
                             timeout: float = _DEFAULT_TIMEOUT_S,
                             workspace: str | None = None) -> dict[str, Any]:
    """Read-only default status probe: `realm status` as an argv list (never a shell).

    Daemon-scoped like `default_transport` (the CLI reports daemon status, not a
    per-sandbox worktree row); per-sandbox GraphStates arrive through the injectable
    `StatusTransport` seam (MCP `status` tool on UAT). `sandbox_id` is validated but
    not interpolated into any shell. Failures raise `RealmUnavailable`.
    """
    if not isinstance(sandbox_id, str) or not sandbox_id.strip():
        raise RealmUnavailable(f"refusing status probe with bad sandbox id: {sandbox_id!r}")
    program = binary or os.environ.get("REALM_BIN") or "realm"
    argv = [program, "status"]
    if workspace:
        argv += ["--workspace", workspace]
    try:
        proc = subprocess.run(argv, shell=False, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RealmUnavailable(f"realm status probe failed: {e}") from e
    if proc.returncode != 0:
        raise RealmUnavailable(f"realm status exited {proc.returncode}: {(proc.stderr or '')[:200]}")
    answer = dict(_parse_status(proc.stdout))
    if not answer.get("state") and "disconnected" in (proc.stdout or "").lower():
        answer["state"] = "disconnected"
    return answer


def poll_lane_state(sandbox_id: str, *, status_transport: StatusTransport | None = None) -> dict[str, Any]:
    """Poll one sandbox through an injectable status transport (read-only).

    Returns the mapped lane state with the raw Realm state attached:
    `{"sandbox_id", "realm_state", "lane_state", "waiting_on_realm",
    "mapping_version"}`. `realm_state` is the normalized raw state (`None` when the
    answer carries none). Unmapped, missing, non-mapping, or unreachable answers
    record `lane_state == "unknown"` (with an `error` note for transport failures),
    never silently dropped. `waiting_on_realm` is true only for `reconciling` /
    `conflicted`. Raises `SwarmError(E_INPUT)` only for a bad `sandbox_id`.
    """
    if not isinstance(sandbox_id, str) or not sandbox_id.strip():
        raise SwarmError(ErrorCode.E_INPUT, "poll_lane_state: sandbox_id must be a non-empty string",
                         sandbox_id=sandbox_id)
    sid = sandbox_id.strip()
    transport = status_transport or default_status_transport
    try:
        answer = transport(sid)
    except RealmUnavailable as e:
        return {"sandbox_id": sid, "realm_state": None, "lane_state": LANE_UNKNOWN,
                "waiting_on_realm": False, "mapping_version": X8MAPPING_VERSION,
                "error": f"unreachable: {e}"}
    if not isinstance(answer, Mapping):
        return {"sandbox_id": sid, "realm_state": None, "lane_state": LANE_UNKNOWN,
                "waiting_on_realm": False, "mapping_version": X8MAPPING_VERSION,
                "error": "no usable answer"}
    raw = _raw_realm_state(answer)
    key = (raw or "").strip().lower() or None
    return {"sandbox_id": sid, "realm_state": key, "lane_state": map_realm_state(key),
            "waiting_on_realm": (key in REALM_WAITING_STATES),
            "mapping_version": X8MAPPING_VERSION}


def waiting_on_realm_candidate(poll: Mapping[str, Any]) -> dict[str, Any] | None:
    """Waiting-on-realm candidacy for a `poll_lane_state` result, else None.

    Shape mirrors `presence.waiting_on_lane`: `{"kind", "detail"}` with the
    `waiting-on-realm` reason and the raw Realm state attached. Lane wiring that
    consumes the candidacy lives with X8Wait; this helper only shapes it.
    """
    if not isinstance(poll, Mapping) or not poll.get("waiting_on_realm"):
        return None
    return {"kind": WAIT_REALM_KIND,
            "detail": {"reason": WAITING_ON_REALM,
                       "sandbox_id": poll.get("sandbox_id"),
                       "realm_state": poll.get("realm_state"),
                       "lane_state": poll.get("lane_state"),
                       "mapping_version": poll.get("mapping_version", X8MAPPING_VERSION)}}
