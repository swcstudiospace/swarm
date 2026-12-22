"""Cross-project dispatch contract (`swarm-foreign-dispatch.v1`, SW-5).

A work unit may name an executor outside Swarm — an Ultrathink uplift
node, a Realm machine node, a GSD phase step, or a generic external
worker — and be dispatched through the sibling's own surface. This
module is Swarm's side of that boundary: the dispatch envelope, the
claim/lease semantics, and the waiting-on-foreign taxonomy record.
The sibling programs build their receiving ends.

Discipline, modelled on the frozen `swarm.lease_contract`:

- Fail-closed validation: a malformed envelope / claim / result is
  a typed :class:`SwarmError` (E-INPUT for caller input, E-CONTRACT
  for a peer violating the contract) — never a partial dispatch.
- Lease TTLs clamp to the lease contract's bounds
  (:data:`MIN_TTL_S`..:data:`MAX_TTL_S`, default
  :data:`DEFAULT_TTL_S`).
- State is DERIVED, never stored: a dispatch's state follows from
  which surface files exist and the lease clock, so the two sides
  can never disagree about a stored state field.

The file surface (v1) is the reference surface every sibling can
speak — GSD phase steps are already file-based. An outbox directory
holds, per dispatch: ``<id>.json`` (the envelope, offered by Swarm,
written atomically), ``<id>.claim.json`` (the foreign claim,
created O_EXCL — first claim wins) and ``<id>.result.json`` (the
foreign completion, written atomically, claim holder only).

Timestamps are ISO-8601 UTC strings at the surface (the wire shape);
callers inject ``now`` so tests and the runner control the clock.
"""

from __future__ import annotations

import copy
import json
import math
import os
import threading
import time
from collections.abc import Callable, Collection
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from swarm.atomic_file import write_text_atomic
from swarm.errors import ErrorCode, SwarmError
from swarm.lease_contract import DEFAULT_TTL_S, MAX_TTL_S, MIN_TTL_S

CONTRACT_VERSION = "swarm-foreign-dispatch.v1"

#: Executor kinds a work unit may name. `external` is the generic
#: worker kind (the reference executor in scripts/foreign_executor.py
#: serves it); the named kinds are the sibling programs' surfaces.
EXECUTOR_KINDS = frozenset({"ultrathink", "realm", "gsd", "external"})

#: Terminal foreign result states.
RESULT_STATES = frozenset({"completed", "failed", "blocked"})


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def clamp_ttl(ttl_s: int) -> int:
    """Validate + clamp a lease TTL to the lease contract's bounds."""
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, int):
        raise SwarmError(ErrorCode.E_INPUT, f"foreign dispatch ttl must be an int, got {ttl_s!r}")
    return max(MIN_TTL_S, min(MAX_TTL_S, ttl_s))


def dispatch_id_for(correlation_id: str, node_id: str, attempt: int) -> str:
    """The deterministic dispatch id for one attempt of one node."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in f"{node_id}")
    return f"fd-{safe}-a{attempt}"


def build_dispatch(
    *,
    correlation_id: str,
    graph_id: str | None,
    node_id: str,
    attempt: int,
    executor: Mapping[str, Any],
    brief: str,
    acceptance: Any = (),
    now: datetime,
    ttl_s: int = DEFAULT_TTL_S,
) -> dict[str, Any]:
    """Validate inputs and build one dispatch envelope (fail-closed)."""
    if not isinstance(executor, Mapping):
        raise SwarmError(ErrorCode.E_INPUT, "executor must be a mapping naming a foreign executor")
    kind = executor.get("kind")
    if kind not in EXECUTOR_KINDS:
        raise SwarmError(ErrorCode.E_INPUT, f"executor kind must be one of {sorted(EXECUTOR_KINDS)}, got {kind!r}")
    target = executor.get("target")
    if target is not None and not isinstance(target, str):
        raise SwarmError(ErrorCode.E_INPUT, f"executor target must be a string, got {target!r}")
    command = executor.get("command")
    if command is not None:
        if not isinstance(command, (list, tuple)) or not command or not all(isinstance(c, str) for c in command):
            raise SwarmError(ErrorCode.E_INPUT, "executor command must be a non-empty list of strings")
        command = [str(c) for c in command]
    ttl = clamp_ttl(ttl_s)
    return {
        "contract": CONTRACT_VERSION,
        "dispatch_id": dispatch_id_for(correlation_id, node_id, attempt),
        "correlation_id": str(correlation_id),
        "graph_id": str(graph_id) if graph_id is not None else None,
        "node_id": str(node_id),
        "attempt": int(attempt),
        "executor": {"kind": kind, "target": target},
        "work": {
            "brief": str(brief),
            "acceptance": [str(a) for a in acceptance] if isinstance(acceptance, (list, tuple)) else [],
            "command": command,
        },
        "lease": {"ttl_s": ttl},
        "offered_at": _iso(now),
    }


def validate_envelope(envelope: Any) -> dict[str, Any]:
    """Re-validate an envelope read back from a surface (fail-closed)."""
    if not isinstance(envelope, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, "dispatch envelope is not a mapping")
    if envelope.get("contract") != CONTRACT_VERSION:
        raise SwarmError(ErrorCode.E_CONTRACT, f"dispatch contract must be {CONTRACT_VERSION}")
    executor = envelope.get("executor")
    if not isinstance(executor, Mapping) or executor.get("kind") not in EXECUTOR_KINDS:
        raise SwarmError(ErrorCode.E_CONTRACT, "dispatch envelope names no known executor kind")
    if not isinstance(envelope.get("dispatch_id"), str) or not envelope["dispatch_id"]:
        raise SwarmError(ErrorCode.E_CONTRACT, "dispatch envelope carries no dispatch_id")
    if not isinstance(envelope.get("node_id"), str) or not envelope["node_id"]:
        raise SwarmError(ErrorCode.E_CONTRACT, "dispatch envelope carries no node_id")
    return envelope


class OutboxSurface:
    """The file surface: one outbox directory shared across the boundary."""

    def __init__(self, root: Path):
        self.root = Path(root)

    # -- paths ------------------------------------------------------
    def _envelope_path(self, dispatch_id: str) -> Path:
        return self.root / f"{dispatch_id}.json"

    def _claim_path(self, dispatch_id: str) -> Path:
        return self.root / f"{dispatch_id}.claim.json"

    def _result_path(self, dispatch_id: str) -> Path:
        return self.root / f"{dispatch_id}.result.json"

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    # -- swarm side -------------------------------------------------
    def offer(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Write the envelope (idempotent for identical content)."""
        checked = validate_envelope(dict(envelope))
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._envelope_path(checked["dispatch_id"])
        existing = self._read_json(path)
        if existing is not None:
            if existing != checked:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"dispatch {checked['dispatch_id']} already offered with different content")
            return checked
        write_text_atomic(path, json.dumps(checked, indent=2, ensure_ascii=False) + "\n")
        return checked

    def list_dispatch_ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name[:-len(".json")] for p in self.root.glob("*.json")
                      if not p.name.endswith((".claim.json", ".result.json")))

    def envelope(self, dispatch_id: str) -> dict[str, Any] | None:
        got = self._read_json(self._envelope_path(dispatch_id))
        return got if got is not None else None

    # -- foreign side -----------------------------------------------
    def claim(self, dispatch_id: str, claimed_by: str, *, now: datetime,
              ttl_s: int | None = None) -> dict[str, Any] | None:
        """Claim a dispatch (first claim wins). None when not claimable."""
        envelope = self.envelope(dispatch_id)
        if envelope is None or self._read_json(self._result_path(dispatch_id)) is not None:
            return None
        ttl = clamp_ttl(ttl_s if ttl_s is not None else envelope.get("lease", {}).get("ttl_s", DEFAULT_TTL_S))
        claim = {
            "dispatch_id": dispatch_id,
            "claimed_by": str(claimed_by),
            "claimed_at": _iso(now),
            "expires_at": _iso(now + timedelta(seconds=ttl)),
            "ttl_s": ttl,
        }
        try:
            fd = os.open(self._claim_path(dispatch_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return None
        except OSError:
            return None
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(claim, indent=2, ensure_ascii=False) + "\n")
        return claim

    def heartbeat(self, dispatch_id: str, claimed_by: str, *, now: datetime) -> dict[str, Any] | None:
        """Extend the claim's expiry (holder only). None when not held."""
        claim = self._read_json(self._claim_path(dispatch_id))
        if claim is None or claim.get("claimed_by") != claimed_by:
            return None
        raw_ttl = claim.get("ttl_s")
        ttl = int(raw_ttl) if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool) else DEFAULT_TTL_S
        claim["expires_at"] = _iso(now + timedelta(seconds=ttl))
        claim["last_heartbeat_at"] = _iso(now)
        write_text_atomic(self._claim_path(dispatch_id), json.dumps(claim, indent=2, ensure_ascii=False) + "\n")
        return claim

    def complete(self, dispatch_id: str, claimed_by: str, result: Mapping[str, Any], *,
                 now: datetime) -> dict[str, Any]:
        """Write the terminal result (claim holder only, fail-closed)."""
        claim = self._read_json(self._claim_path(dispatch_id))
        if claim is None or claim.get("claimed_by") != claimed_by:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"dispatch {dispatch_id} is not held by {claimed_by!r}")
        state = result.get("state")
        if state not in RESULT_STATES:
            raise SwarmError(ErrorCode.E_CONTRACT, f"result state must be one of {sorted(RESULT_STATES)}")
        record = {
            "dispatch_id": dispatch_id,
            "state": state,
            "summary_md": str(result.get("summary_md") or ""),
            "artifacts": [str(a) for a in result.get("artifacts") or []],
            "exit_code": result.get("exit_code") if isinstance(result.get("exit_code"), int) else None,
            "blockers": [str(b) for b in result.get("blockers") or []],
            "completed_by": claimed_by,
            "completed_at": _iso(now),
        }
        write_text_atomic(self._result_path(dispatch_id), json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        return record

    # -- shared reads -------------------------------------------------
    def claim_of(self, dispatch_id: str) -> dict[str, Any] | None:
        return self._read_json(self._claim_path(dispatch_id))

    def result_of(self, dispatch_id: str) -> dict[str, Any] | None:
        return self._read_json(self._result_path(dispatch_id))

    def status(self, dispatch_id: str, *, now: datetime) -> str:
        """Derive the dispatch state from the surface + the lease clock."""
        if self.envelope(dispatch_id) is None:
            return "unknown"
        result = self.result_of(dispatch_id)
        if result is not None:
            return str(result.get("state") or "unknown")
        claim = self.claim_of(dispatch_id)
        if claim is None:
            return "offered"
        expires = _parse_iso(claim.get("expires_at"))
        if expires is not None and now.astimezone(timezone.utc) > expires:
            return "expired"
        return "claimed"

    def foreign_wait(self, dispatch_id: str, *, now: datetime) -> dict[str, Any] | None:
        """The waiting-on-foreign taxonomy record for a live dispatch.

        None for terminal / unknown dispatches. The foreign state is
        attached exactly as derived — never guessed: an unreadable
        surface reports what it could read and no more.
        """
        state = self.status(dispatch_id, now=now)
        if state in RESULT_STATES or state == "unknown":
            return None
        envelope = self.envelope(dispatch_id) or {}
        claim = self.claim_of(dispatch_id)
        return {
            "state": "waiting-on-foreign",
            "dispatch_id": dispatch_id,
            "node_id": envelope.get("node_id"),
            "executor": envelope.get("executor") or {},
            "foreign_state": state,
            "offered_at": envelope.get("offered_at"),
            "claimed_by": (claim or {}).get("claimed_by"),
            "lease_expires_at": (claim or {}).get("expires_at"),
            "observed_at": _iso(now),
        }


# -- foreign-dispatch receiver (U32, agent-swarm side) -----------------------
#
# The receiving end of the contract above, as DATA: an envelope
# ``{source, operation, payload, deadline}`` arrives, is strictly validated,
# policy-checked against a constructor allowlist, deadline-checked on the
# receive path, and only then handed — payload deep-copied — to the one
# capability injected at construction. The receiver itself reads no
# environment, filesystem, or network and consults no globals for behaviour;
# the injected capability is its only authority. The live Realm-side
# deployment is external (UNKNOWN-02) and deferred: see
# :class:`DeferredRealmReceiver`.

#: The exact field set of a foreign-dispatch receive envelope. Extra fields
#: are refused: they are how smuggled authority (env, command, capabilities)
#: would enter the receive path.
RECEIVE_FIELDS = frozenset({"source", "operation", "payload", "deadline"})


class ForeignReceiveError(SwarmError):
    """Base for typed foreign-receiver refusals (taxonomy codes pinned per subclass)."""


class ForeignEnvelopeError(ForeignReceiveError):
    """Malformed receive envelope (peer data violating the contract)."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_CONTRACT, message)


class ForeignPolicyError(ForeignReceiveError):
    """Non-allowlisted (source, operation), refused before dispatch."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_POLICY, message)


class ForeignTimeoutError(ForeignReceiveError):
    """Deadline already expired on the receive path, refused before dispatch."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_TIMEOUT, message)


class ForeignDeferredError(ForeignReceiveError):
    """The external Realm-side receiver is not deployed yet (deferred)."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_DEP, message)


def _require_json_like(value: Any, path: str) -> None:
    """Refuse payload values that are not plain JSON-shaped DATA."""
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ForeignEnvelopeError(f"foreign dispatch payload {path} must be finite, got {value!r}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _require_json_like(item, f"{path}[{index}]")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ForeignEnvelopeError(f"foreign dispatch payload {path} keys must be strings, got {key!r}")
            _require_json_like(item, f"{path}.{key}")
        return
    raise ForeignEnvelopeError(f"foreign dispatch payload {path} is not JSON-like data, got {type(value).__name__}")


def _freeze_json_like(value: Any, path: str) -> Any:
    """Validate and rebuild ``value`` as plain JSON data.

    The rebuild never aliases the caller's objects: mappings (including
    custom ``Mapping`` implementations whose ``deepcopy``/views may leak
    mutable state) become plain dicts, lists become plain lists,
    and scalar subclasses (``str``/``int``/``float``) are normalised to the
    plain builtin. ``bool`` is checked before ``int`` (bool is an int
    subclass) so booleans stay booleans.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return str(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ForeignEnvelopeError(f"foreign dispatch payload {path} must be finite, got {value!r}")
        return float(value)
    if isinstance(value, list):
        return [_freeze_json_like(item, f"{path}[{index}]") for index, item in enumerate(list(value))]
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in list(value.items()):
            if not isinstance(key, str):
                raise ForeignEnvelopeError(f"foreign dispatch payload {path} keys must be strings, got {key!r}")
            frozen[str(key)] = _freeze_json_like(item, f"{path}.{key}")
        return frozen
    raise ForeignEnvelopeError(f"foreign dispatch payload {path} is not JSON-like data, got {type(value).__name__}")


def _deadline_epoch(value: Any) -> float:
    """Normalise a deadline (epoch number or ISO-8601 string) to epoch seconds."""
    if isinstance(value, bool):
        raise ForeignEnvelopeError(f"foreign dispatch deadline must be epoch seconds or ISO-8601, got {value!r}")
    if isinstance(value, (int, float)):
        try:
            epoch = float(value)
        except OverflowError as exc:
            raise ForeignEnvelopeError(f"foreign dispatch deadline must be finite, got {value!r}") from exc
        if not math.isfinite(epoch):
            raise ForeignEnvelopeError(f"foreign dispatch deadline must be finite, got {value!r}")
        return epoch
    if isinstance(value, str):
        parsed = _parse_iso(value)
        if parsed is not None:
            try:
                return parsed.timestamp()
            except (OverflowError, OSError, ValueError) as exc:
                raise ForeignEnvelopeError(
                    f"foreign dispatch deadline must be epoch seconds or ISO-8601, got {value!r}") from exc
    raise ForeignEnvelopeError(f"foreign dispatch deadline must be epoch seconds or ISO-8601, got {value!r}")


def _validate_receive_envelope(envelope: Any) -> tuple[str, str, Mapping[str, Any], float]:
    """Strictly validate one receive envelope (fail-closed, pre-policy)."""
    if not isinstance(envelope, Mapping):
        raise ForeignEnvelopeError("foreign dispatch envelope is not a mapping")
    fields = set(envelope.keys())
    if fields != RECEIVE_FIELDS:
        raise ForeignEnvelopeError(
            f"foreign dispatch envelope fields must be exactly {sorted(RECEIVE_FIELDS)}, "
            f"got {sorted(str(f) for f in fields)}")
    source = envelope["source"]
    if not isinstance(source, str) or not source.strip():
        raise ForeignEnvelopeError(f"foreign dispatch source must be a non-empty string, got {source!r}")
    operation = envelope["operation"]
    if not isinstance(operation, str) or not operation.strip():
        raise ForeignEnvelopeError(f"foreign dispatch operation must be a non-empty string, got {operation!r}")
    payload = envelope["payload"]
    if not isinstance(payload, Mapping):
        raise ForeignEnvelopeError("foreign dispatch payload must be a mapping")
    # Freeze BEFORE dispatch: rebuild as plain JSON data so no mutable
    # structure of the caller's (custom Mapping / subclass) can alias
    # into the capability's copy.
    frozen_payload = _freeze_json_like(payload, "payload")
    return source.strip(), operation.strip(), frozen_payload, _deadline_epoch(envelope["deadline"])


class ForeignReceiver:
    """Receive foreign-dispatch envelopes and dispatch to an injected capability.

    ``allowed`` maps source → operations that source may invoke; it is copied
    and frozen at construction, so mutating the caller's mapping afterwards
    cannot widen policy. ``capability(operation, payload)`` is the ONLY
    authority the receive path can reach — passed in, never read from globals,
    environment, filesystem, or network. ``clock`` defaults to
    :func:`time.time` (the ``RealmProfile`` injection pattern).
    """

    def __init__(
        self,
        *,
        allowed: Mapping[str, Collection[str]],
        capability: Callable[[str, Mapping[str, Any]], Any],
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(allowed, Mapping):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: allowed must map source to operations")
        frozen: dict[str, frozenset[str]] = {}
        for source, operations in allowed.items():
            if not isinstance(source, str) or not source.strip():
                raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: allowlist source must be a non-empty string, got {source!r}")
            stripped_source = source.strip()
            if stripped_source in frozen:
                # Two keys differing only by surrounding whitespace would
                # silently overwrite each other in the frozen allowlist.
                raise SwarmError(ErrorCode.E_INPUT,
                                 f"ForeignReceiver: duplicate allowlist source after stripping whitespace: {source!r}")
            if isinstance(operations, (str, bytes)) or not isinstance(operations, Collection):
                raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: operations for {source!r} must be a collection of strings, got {operations!r}")
            ops: set[str] = set()
            for operation in operations:
                if not isinstance(operation, str) or not operation.strip():
                    raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: allowlisted operation must be a non-empty string, got {operation!r}")
                ops.add(operation.strip())
            frozen[stripped_source] = frozenset(ops)
        if not callable(capability):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: capability must be callable")
        if clock is not None and not callable(clock):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: clock must be callable")
        self._allowed = frozen
        self._capability = capability
        self._clock = clock or time.time

    def _now(self) -> float:
        try:
            now = float(self._clock())
        except (TypeError, ValueError, OverflowError) as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"ForeignReceiver: clock returned a non-numeric reading: {exc}") from exc
        if not math.isfinite(now):
            raise SwarmError(ErrorCode.E_INTERNAL, f"ForeignReceiver: clock returned a non-finite reading: {now!r}")
        return now

    def receive(self, envelope: Any) -> dict[str, Any]:
        """Validate → policy → deadline → dispatch, in that pinned order.

        Refusals are typed and pre-dispatch (the capability is untouched):
        malformed envelope ``E-CONTRACT``, non-allowlisted
        source/operation ``E-POLICY``, expired deadline ``E-TIMEOUT``.
        The capability runs on a daemon worker thread bounded by the
        deadline: ``receive`` raises ``E-TIMEOUT`` promptly if the
        deadline passes before it returns (its result is then discarded;
        the worker itself cannot be killed Python-side, but the caller
        is unblocked), and also if the clock has passed the deadline by
        the time the capability returns.
        """
        source, operation, payload, deadline = _validate_receive_envelope(envelope)
        if operation not in self._allowed.get(source, frozenset()):
            raise ForeignPolicyError(
                f"foreign dispatch refused by policy: ({source!r}, {operation!r}) is not allowlisted")
        now = self._now()
        if now > deadline:
            raise ForeignTimeoutError(
                f"foreign dispatch deadline expired for ({source!r}, {operation!r}): deadline {deadline!r} < now {now!r}")
        # payload is already a frozen plain-data copy built by validation;
        # deepcopy of plain data is safe defence-in-depth.
        outcome: dict[str, Any] = {}

        def _run() -> None:
            try:
                outcome["result"] = self._capability(operation, copy.deepcopy(payload))
            except Exception as exc:  # noqa: BLE001 - re-raised/mapped on the caller thread below
                outcome["error"] = exc

        worker = threading.Thread(target=_run, daemon=True, name="foreign-dispatch-capability")
        try:
            worker.start()
        except RuntimeError as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"ForeignReceiver: could not start capability worker: {exc}") from exc
        remaining = deadline - now
        slice_s = min(max(remaining, 0.001), 0.05)
        while worker.is_alive():
            worker.join(timeout=slice_s)
            if not worker.is_alive():
                break
            checked = self._now()
            if checked > deadline:
                raise ForeignTimeoutError(
                    f"foreign dispatch deadline expired for ({source!r}, {operation!r}): "
                    f"capability did not return before deadline {deadline!r} (now {checked!r})")
        finished = self._now()
        if finished > deadline:
            raise ForeignTimeoutError(
                f"foreign dispatch deadline expired for ({source!r}, {operation!r}): "
                f"capability returned after deadline {deadline!r} (now {finished!r}); result discarded")
        if "error" in outcome:
            exc = outcome["error"]
            if isinstance(exc, SwarmError):
                raise exc
            raise SwarmError(
                ErrorCode.E_INTERNAL,
                f"foreign dispatch capability fault for operation {operation!r}: {exc}") from exc
        return {"source": source, "operation": operation, "status": "completed", "result": outcome.get("result")}


class DeferredRealmReceiver:
    """Fail-closed stand-in until the Realm-side receiver is deployed (UNKNOWN-02)."""

    def receive(self, envelope: Any) -> dict[str, Any]:
        raise ForeignDeferredError(
            "Realm foreign-dispatch receiver is deferred (DECISION-D10, UNKNOWN-02: "
            "external Realm repo is not in this workspace); inject a capability into "
            "ForeignReceiver, or deploy the Realm-side receiver in a later unit")
