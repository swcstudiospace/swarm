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
import hashlib
import hmac
import inspect
import json
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterator, MutableMapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from swarm.atomic_file import dir_lock, write_text_atomic
from swarm.errors import ErrorCode, SwarmError
from swarm.lease_contract import DEFAULT_TTL_S, MAX_TTL_S, MIN_TTL_S
from swarm.continuum import kernel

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


def dispatch_id_for(correlation_id: str, node_id: str, attempt: int, rework_loops: int = 0) -> str:
    """The deterministic dispatch id for one attempt of one node. A rework keeps the attempt, so it adds its loop."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in f"{node_id}")
    return f"fd-{safe}-a{attempt}" + (f".r{rework_loops}" if rework_loops else "")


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
    rework_loops: int = 0,
    claim_window_s: float = 0,
) -> dict[str, Any]:
    """Validate inputs and build one dispatch envelope (fail-closed).

    The offer can be claimed for the lease TTL after `now`, or for `claim_window_s` when that is longer."""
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
        "dispatch_id": dispatch_id_for(correlation_id, node_id, attempt, rework_loops),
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
        "claim_window_s": max(ttl, math.ceil(claim_window_s)),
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

    def _withdrawn_path(self, dispatch_id: str) -> Path:
        return self.root / f"{dispatch_id}.withdrawn.json"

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
                      if not p.name.endswith((".claim.json", ".result.json", ".withdrawn.json")))

    def envelope(self, dispatch_id: str) -> dict[str, Any] | None:
        got = self._read_json(self._envelope_path(dispatch_id))
        return got if got is not None else None

    def withdraw(self, dispatch_id: str, *, now: datetime) -> None:
        """Swarm stopped waiting: nobody may claim this offer any more."""
        write_text_atomic(self._withdrawn_path(dispatch_id),
                          json.dumps({"dispatch_id": dispatch_id, "withdrawn_at": _iso(now)}) + "\n")

    # -- foreign side -----------------------------------------------
    def claim(self, dispatch_id: str, claimed_by: str, *, now: datetime,
              ttl_s: int | None = None) -> dict[str, Any] | None:
        """Claim a dispatch (first claim wins; an expired claim may be taken over). None when not claimable."""
        envelope = self.envelope(dispatch_id)
        if envelope is None or self._read_json(self._result_path(dispatch_id)) is not None:
            return None
        if self._withdrawn_path(dispatch_id).exists():
            return None
        lease_ttl = envelope.get("lease", {}).get("ttl_s", DEFAULT_TTL_S)
        offered = _parse_iso(envelope.get("offered_at"))
        window = envelope.get("claim_window_s", lease_ttl)
        if offered is None or now > offered + timedelta(seconds=window):
            return None
        ttl = clamp_ttl(ttl_s if ttl_s is not None else lease_ttl)
        claim = {
            "dispatch_id": dispatch_id,
            "claimed_by": str(claimed_by),
            "claimed_at": _iso(now),
            "expires_at": _iso(now + timedelta(seconds=ttl)),
            "ttl_s": ttl,
        }
        text = json.dumps(claim, indent=2, ensure_ascii=False) + "\n"
        try:
            fd = os.open(self._claim_path(dispatch_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            with dir_lock(self.root):  # one taker per expired claim; a holder's heartbeat or result waits
                held = self._read_json(self._claim_path(dispatch_id))
                expires = _parse_iso((held or {}).get("expires_at"))
                if expires is None or now <= expires or self._result_path(dispatch_id).exists():
                    return None
                write_text_atomic(self._claim_path(dispatch_id), text)
            return claim
        except OSError:
            return None
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return claim

    def heartbeat(self, dispatch_id: str, claimed_by: str, *, now: datetime) -> dict[str, Any] | None:
        """Extend the claim's expiry (holder only). None when not held."""
        with dir_lock(self.root):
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
        with dir_lock(self.root):
            if (self._read_json(self._claim_path(dispatch_id)) or {}).get("claimed_by") != claimed_by:
                raise SwarmError(ErrorCode.E_CONTRACT, f"dispatch {dispatch_id} is not held by {claimed_by!r}")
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
# ``{source, operation, payload, deadline, signature}`` arrives, is strictly
# validated, AUTHENTICATED (an HMAC-SHA256 signature, keyed by a per-source
# secret injected at construction, over the source/operation/payload/deadline
# — the caller-asserted ``source`` string alone never authorises dispatch),
# policy-checked against a constructor allowlist, deadline-checked on the
# receive path (including a receiver-imposed horizon, so even a validly
# signed far-future deadline is refused), and only then handed — payload
# deep-copied — to the one capability injected at construction. The receiver
# itself reads no environment, filesystem, or network and consults no
# globals for behaviour; the injected capability and secrets are its only
# authority. The live Realm-side deployment is external (UNKNOWN-02) and
# deferred: see :class:`DeferredRealmReceiver`.

#: The exact field set of a foreign-dispatch receive envelope. Extra fields
#: are refused: they are how smuggled authority (env, command, capabilities)
#: would enter the receive path.
RECEIVE_FIELDS = frozenset({"source", "operation", "payload", "deadline", "signature"})

#: Payload bounds (fail-closed): untrusted payloads are refused beyond these
#: so the receive path copies a bounded amount of data and cannot be driven
#: into RecursionError by nesting.
MAX_PAYLOAD_DEPTH = 32
MAX_PAYLOAD_ELEMENTS = 10_000
MAX_PAYLOAD_STRING_CHARS = 100_000
MAX_PAYLOAD_INT_BITS = 4096
#: Aggregate bound over every string/key char and scalar magnitude in one
#: payload, charged per occurrence: aliasing one huge string under many
#: keys must not expand the pre-auth canonical message without bound.
MAX_PAYLOAD_TOTAL_CHARS = 1_000_000
MAX_CANONICAL_RECEIVE_BYTES = 8_000_000
#: Bound on source/operation identity strings, checked before any
#: encode/strip copy of caller-supplied values in the receive path.
MAX_RECEIVE_IDENTITY_CHARS = 256

#: Receiver-imposed deadline horizon: a (signed) deadline further than this
#: many seconds beyond the receiver's clock is refused.
MAX_DEADLINE_HORIZON_S = float(MAX_TTL_S)

#: Cap on still-live timed-out workers retained after abandonment
#: (see ``receive``): a detached worker may be abandoned once
#: ``abandon_grace_s`` has elapsed, up to this many live zombies.
MAX_ABANDONED_WORKERS = 4

#: Pre-authentication work budget, PER CALLER when the transport
#: supplies a ``caller`` identity to ``receive``: the bounds scan +
#: freeze + canonicalise + HMAC needed to verify a signature is the
#: expensive part of ``receive`` and runs before authentication
#: succeeds. Bucketing by the *claimed* (source, operation) pair is
#: NOT used for known pairs: an unauthenticated peer can claim any
#: known pair with a bad signature and drain that pair's bucket, and
#: the cheap-refusal degradation would then refuse valid envelopes
#: for the targeted pair (starvation within the pair). Instead,
#: with no caller identity known-pair verification is never gated
#: by a bucket (a per-pair bucket is accounting only, so a bad-
#: signature flood cannot starve legitimate anonymous envelopes
#: for that pair); with a caller identity the bucket is keyed
#: by that caller (transport-authenticated peer), so one caller's
#: flood cannot starve a different caller, and a caller's own
#: bucket refills over time. Unknown/malformed envelopes run the
#: same dummy verification work under the caller bucket (or one
#: shared bucket when no caller is supplied), so pair validity is
#: not revealed by skipping work. Only an actually ADMITTED dispatch
#: refunds a caller-bucket token.
PREAUTH_BURST_TOKENS = 16
PREAUTH_REFILL_PER_S = 4.0
#: Cap on distinct caller pre-auth buckets; callers beyond the cap
#: collapse onto one shared bucket so rotating invented identities
#: cannot grow the table without bound.
MAX_PREAUTH_BUCKETS = 1024
_DUMMY_SECRET = b"\x00" * 32
_MALFORMED_PREAUTH_KEY = ("", "")
_SHARED_UNKNOWN_PREAUTH_KEY = ("", "unknown")
_GLOBAL_PREAUTH_KEY = ("caller", "shared")

#: Serialises replay-store check/prune/insert across ALL receiver
#: instances sharing a store in this process. A per-instance lock
#: cannot provide the cross-instance single-use guarantee: two
#: instances could both pass the seen-check before either inserts.
_GLOBAL_REPLAY_LOCK = threading.Lock()

#: Cap on retained replay-store entries. Only authenticated envelopes are
#: inserted, but a holder of a valid secret could flood distinct valid
#: envelopes (each retained until its deadline, up to the horizon above):
#: at the cap, admission is refused fail-closed (E-CAPACITY) instead of
#: growing without bound or evicting a live entry (which would reopen
#: replay). Expired entries are pruned at admission, freeing capacity.
#: The full-store prune scan is amortized (see ``ForeignReceiver``): it
#: runs only once the earliest retained deadline has passed, or at
#: capacity, never an O(n) scan on every admission.
MAX_REPLAY_ENTRIES = 10_000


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


class ForeignAuthError(ForeignPolicyError):
    """Unauthenticated envelope: missing/invalid signature, refused pre-dispatch."""


class ForeignTimeoutError(ForeignReceiveError):
    """Deadline already expired on the receive path, refused before dispatch."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_TIMEOUT, message)


class ForeignDeferredError(ForeignReceiveError):
    """The external Realm-side receiver is not deployed yet (deferred)."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_DEP, message)


def _safe_desc(value: Any) -> str:
    """Bounded, crash-proof description of an untrusted value for errors.

    Never repr/str()s the value: repr of an int beyond
    ``int_max_str_digits`` raises ValueError, and repr of a huge string
    forces an unbounded copy into the message.
    """
    if isinstance(value, bool):
        return f"bool {value}"
    if isinstance(value, int):
        return f"int (bit_length {value.bit_length()})"
    if isinstance(value, str):
        return f"str of length {len(value)}"
    if isinstance(value, float):
        return f"float {value!r}" if math.isfinite(value) else "float (non-finite)"
    return type(value).__name__


def _require_utf8_encodable(text: str, path: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ForeignEnvelopeError(
            f"foreign dispatch payload {path} contains a lone surrogate") from exc


def _freeze_json_like(value: Any, path: str, depth: int = 0, budget: dict[str, int] | None = None) -> Any:
    """Validate and rebuild ``value`` as plain JSON data, within bounds.

    The rebuild never aliases the caller's objects: mappings (including
    custom ``Mapping`` implementations whose ``deepcopy``/views may leak
    mutable state) become plain dicts, lists become plain lists,
    and scalar subclasses (``str``/``int``/``float``) are normalised to the
    plain builtin. ``bool`` is checked before ``int`` (bool is an int
    subclass) so booleans stay booleans. Depth, total element count, string
    length, and integer magnitude are bounded (see ``MAX_PAYLOAD_*``) so a
    hostile payload is refused with :class:`ForeignEnvelopeError` instead
    of exhausting the stack or forcing an unbounded copy.
    """
    if budget is None:
        budget = {"remaining": MAX_PAYLOAD_ELEMENTS, "chars": MAX_PAYLOAD_TOTAL_CHARS}

    def _charge(n: int = 1) -> None:
        budget["remaining"] -= n
        if budget["remaining"] < 0:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload exceeds {MAX_PAYLOAD_ELEMENTS} elements at {path}")

    def _charge_chars(n: int) -> None:
        budget["chars"] -= n
        if budget["chars"] < 0:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload exceeds {MAX_PAYLOAD_TOTAL_CHARS} aggregate characters at {path}")

    if depth > MAX_PAYLOAD_DEPTH:
        raise ForeignEnvelopeError(
            f"foreign dispatch payload {path} exceeds maximum depth {MAX_PAYLOAD_DEPTH}")
    _charge()
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if len(value) > MAX_PAYLOAD_STRING_CHARS:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload {path} string exceeds {MAX_PAYLOAD_STRING_CHARS} characters")
        _charge_chars(len(value))
        _require_utf8_encodable(str(value), path)
        return str(value)
    if isinstance(value, int):
        if value.bit_length() > MAX_PAYLOAD_INT_BITS:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload {path} integer exceeds {MAX_PAYLOAD_INT_BITS} bits")
        _charge_chars(len(str(value)))
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ForeignEnvelopeError(f"foreign dispatch payload {path} must be finite, got {value!r}")
        _charge_chars(32)
        return float(value)
    if isinstance(value, list):
        return [_freeze_json_like(item, f"{path}[{index}]", depth + 1, budget)
                for index, item in enumerate(list(value))]
    if isinstance(value, Mapping):

        def checked_key(key: Any) -> str:
            if not isinstance(key, str):
                raise ForeignEnvelopeError(
                    f"foreign dispatch payload {path} keys must be strings, got {type(key).__name__}")
            if len(key) > MAX_PAYLOAD_STRING_CHARS:
                raise ForeignEnvelopeError(
                    f"foreign dispatch payload {path} key exceeds {MAX_PAYLOAD_STRING_CHARS} characters")
            _charge_chars(len(key))
            _require_utf8_encodable(str(key), path)
            return str(key)

        return {checked_key(key): _freeze_json_like(item, f"{path}.{key}", depth + 1, budget)
                for key, item in list(value.items())}
    raise ForeignEnvelopeError(f"foreign dispatch payload {path} is not JSON-like data, got {type(value).__name__}")


def _deadline_epoch(value: Any) -> int | float:
    """Normalise a deadline (epoch number or ISO-8601 string) to epoch seconds.

    Integral deadlines stay ``int`` end-to-end so values beyond float53
    canonicalise to the literal signed int (horizon refusal happens
    after authentication in ``receive``); only absurd magnitudes
    beyond ``MAX_PAYLOAD_INT_BITS`` are refused here.
    """
    # Never repr() the untrusted value: repr of an int beyond
    # int_max_str_digits raises ValueError, escaping the typed contract.
    if isinstance(value, bool):
        raise ForeignEnvelopeError("foreign dispatch deadline must be epoch seconds or ISO-8601, got bool")
    if isinstance(value, int):
        if value.bit_length() > MAX_PAYLOAD_INT_BITS:
            raise ForeignEnvelopeError(
                f"foreign dispatch deadline must be finite: integer bit_length {value.bit_length()} "
                f"exceeds {MAX_PAYLOAD_INT_BITS}")
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ForeignEnvelopeError("foreign dispatch deadline must be finite, got float")
        return float(value)
    if isinstance(value, str):
        parsed = _parse_iso(value)
        if parsed is not None:
            try:
                return parsed.timestamp()
            except (OverflowError, OSError, ValueError) as exc:
                raise ForeignEnvelopeError(
                    f"foreign dispatch deadline must be epoch seconds or ISO-8601, got str of length {len(value)}") from exc
    desc = f"str of length {len(value)}" if isinstance(value, str) else type(value).__name__
    raise ForeignEnvelopeError(f"foreign dispatch deadline must be epoch seconds or ISO-8601, got {desc}")


def _secret_bytes(secret: Any) -> bytes:
    if isinstance(secret, bytes) and secret:
        return secret
    if isinstance(secret, str) and secret:
        try:
            return secret.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise SwarmError(ErrorCode.E_INPUT,
                             "ForeignReceiver: per-source secret must be UTF-8 encodable") from exc
    raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: per-source secret must be a non-empty str or bytes")


def _canonical_receive_message(source: str, operation: str, payload: Any, deadline_epoch: int | float) -> bytes:
    """The one wire canonical form (pinned cross-language).

    JSON with sorted keys and ``(",", ":")`` separators over
    ``{source, operation, payload, deadline}`` where ``source``/
    ``operation`` are stripped, ``payload`` is the frozen plain-JSON
    form (see :func:`_freeze_json_like`), and ``deadline`` is epoch
    seconds as an ``int`` when integral, else a ``float``. An external
    signer MUST canonicalise an ISO-8601 deadline to epoch seconds
    and an integral float/int deadline to the integer form; signing
    the raw int, float, or ISO spelling interchangeably then verifies
    identically.
    """
    if isinstance(deadline_epoch, int):
        canonical_deadline: int | float = int(deadline_epoch)
    else:
        epoch = float(deadline_epoch)
        canonical_deadline = int(epoch) if epoch.is_integer() else epoch
    try:
        encoded = json.dumps(
            {"source": source, "operation": operation, "payload": payload, "deadline": canonical_deadline},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError) as exc:
        raise ForeignEnvelopeError("foreign dispatch envelope is not UTF-8 encodable") from exc
    if len(encoded) > MAX_CANONICAL_RECEIVE_BYTES:
        raise ForeignEnvelopeError(
            f"foreign dispatch canonical message exceeds {MAX_CANONICAL_RECEIVE_BYTES} bytes")
    return encoded


def _positional_arity(capability: Callable[..., Any]) -> tuple[int, bool]:
    """(explicit positional count before any ``*args``, has_varargs).

    ``*args`` is ambiguous past its first slot: a varargs callable
    expecting exactly (op, payload, cancel) must not receive a 4th
    idempotency argument that shifts its semantics, so varargs counts
    for cancel (3 args) but never for idempotency (4 args).
    """
    try:
        signature = inspect.signature(capability)
    except (TypeError, ValueError):
        return 0, False
    # Stop at *args/**kwargs: parameters after them are not counted, and a
    # VAR_POSITIONAL appearing only there does not make this a varargs callable.
    explicit = 0
    for param in signature.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return explicit, True
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            break
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            explicit += 1
    return explicit, False


def _accepts_cancel_argument(capability: Callable[..., Any]) -> bool:
    """Whether ``capability`` can be called with a third positional argument.

    Handles callable instances and ``functools.partial`` (signature
    already reflects bound arguments), defaults, and ``*args``.
    Unintrospectable callables fall back to the two-argument form.
    """
    explicit, has_varargs = _positional_arity(capability)
    return explicit >= 3 or has_varargs


def _accepts_idempotency_argument(capability: Callable[..., Any]) -> bool:
    """Whether ``capability`` has an explicit 4th positional parameter.

    Varargs alone do NOT count: passing a 4th key to a ``*args``
    callable expecting exactly 3 arguments would shift its meaning.
    """
    explicit, has_varargs = _positional_arity(capability)
    return explicit >= 4 and not has_varargs


def receive_signature(secret: str | bytes, source: str, operation: str, payload: Any, deadline: Any) -> str:
    """Sender-side helper: HMAC-SHA256 over source/operation/payload/deadline.

    Signing binds the deadline (and every other signed field) to the
    per-source secret, so none of them can be altered after signing.
    The signed bytes are :func:`_canonical_receive_message` — see its
    docstring for the pinned int-vs-float-vs-ISO deadline form.
    """
    if not isinstance(source, str) or len(source) > MAX_RECEIVE_IDENTITY_CHARS or not source.strip():
        raise ForeignEnvelopeError(f"foreign dispatch source must be a non-empty string, got {_safe_desc(source)}")
    if not isinstance(operation, str) or len(operation) > MAX_RECEIVE_IDENTITY_CHARS or not operation.strip():
        raise ForeignEnvelopeError(f"foreign dispatch operation must be a non-empty string, got {_safe_desc(operation)}")
    if not isinstance(payload, Mapping):
        raise ForeignEnvelopeError("foreign dispatch payload must be a mapping")
    try:
        frozen = _freeze_json_like(payload, "payload")
    except RecursionError as exc:
        raise ForeignEnvelopeError("foreign dispatch payload exceeds maximum depth") from exc
    message = _canonical_receive_message(source.strip(), operation.strip(), frozen, _deadline_epoch(deadline))
    return hmac.new(_secret_bytes(secret), message, hashlib.sha256).hexdigest()


def _check_payload_bounds(value: Any) -> None:
    """Cheap pre-auth bounds scan: count elements/chars per occurrence
    iteratively, without copying strings or building frozen structures,
    so aliased payloads abort at the caps before any copy work."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    elements = 1
    if elements > MAX_PAYLOAD_ELEMENTS:
        raise ForeignEnvelopeError(
            f"foreign dispatch payload exceeds {MAX_PAYLOAD_ELEMENTS} elements")
    chars = 0

    def _push(child: Any, depth: int) -> None:
        nonlocal elements
        elements += 1
        if elements > MAX_PAYLOAD_ELEMENTS:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload exceeds {MAX_PAYLOAD_ELEMENTS} elements")
        stack.append((child, depth))

    def scan_next() -> bool | None:
        nonlocal chars
        if not stack:
            return True
        item, depth = stack.pop()
        if depth > MAX_PAYLOAD_DEPTH:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload exceeds maximum depth {MAX_PAYLOAD_DEPTH}")
        if isinstance(item, str):
            chars += len(item)
        elif isinstance(item, Mapping):
            # Lazy iteration (no list() copy): _push caps elements per
            # item, so a growing/generator mapping aborts at the cap
            # instead of materialising unboundedly.
            try:
                pairs = iter(item.items())
            except Exception as exc:
                raise ForeignEnvelopeError(
                    "foreign dispatch payload mapping is not iterable") from exc

            def scan_entry(entry: tuple[Any, Any]) -> None:
                nonlocal chars
                key, sub = entry
                if isinstance(key, str):
                    chars += len(key)
                elif isinstance(key, bool) or key is None:
                    chars += 4
                elif isinstance(key, int):
                    if key.bit_length() > MAX_PAYLOAD_INT_BITS:
                        raise ForeignEnvelopeError(
                            f"foreign dispatch payload integer exceeds {MAX_PAYLOAD_INT_BITS} bits")
                    chars += len(str(key))
                elif isinstance(key, float):
                    chars += 32
                else:
                    chars += 32
                if chars > MAX_PAYLOAD_TOTAL_CHARS:
                    raise ForeignEnvelopeError(
                        f"foreign dispatch payload exceeds {MAX_PAYLOAD_TOTAL_CHARS} aggregate characters")
                _push(sub, depth + 1)

            kernel.each(scan_entry, pairs)
        elif isinstance(item, (list, tuple)):
            # Tuples are counted here (bounded) then fail-closed in
            # _freeze_json_like as not JSON-like.
            kernel.each(lambda sub: _push(sub, depth + 1), item)
        elif isinstance(item, bool) or item is None:
            chars += 4
        elif isinstance(item, int):
            # Bit-length BEFORE any str() conversion: an int beyond
            # int_max_str_digits would raise a raw ValueError from str(),
            # and merely-huge ints force an expensive decimal conversion.
            if item.bit_length() > MAX_PAYLOAD_INT_BITS:
                raise ForeignEnvelopeError(
                    f"foreign dispatch payload integer exceeds {MAX_PAYLOAD_INT_BITS} bits")
            chars += len(str(item))
        elif isinstance(item, float):
            chars += 32
        else:
            chars += 32
        if chars > MAX_PAYLOAD_TOTAL_CHARS:
            raise ForeignEnvelopeError(
                f"foreign dispatch payload exceeds {MAX_PAYLOAD_TOTAL_CHARS} aggregate characters")
        return None

    kernel.unfold(scan_next)


def _idempotency_key_for(source: str, operation: str, payload: Any) -> str:
    """Stable idempotency key for one logical dispatch.

    Derived from (source, operation, frozen payload) ONLY — not the
    envelope signature — so a legitimate retry signed with a fresh
    deadline presents the SAME key as the timed-out attempt, and a
    capability honouring the key can deduplicate its side effect.
    (A verbatim retry of a captured envelope stays refused by the
    replay store; it never reaches the capability.)
    """
    encoded = json.dumps(
        {"source": source, "operation": operation, "payload": payload},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _best_effort_fields(envelope: Any) -> tuple[str, str, Any, Any, str]:
    """Best-effort field extraction for dummy (timing-uniform) work on
    a malformed envelope. Never raises; unusable fields fall back to
    inert stand-ins so the dummy pipeline mirrors the real one."""
    if not isinstance(envelope, Mapping):
        return "unknown", "unknown", {}, 0, ""

    def _get(key: str) -> Any:
        try:
            return envelope.get(key)
        except Exception:  # noqa: BLE001 - hostile mapping: dummy work only
            return None

    source, operation = _get("source"), _get("operation")
    payload, deadline, signature = _get("payload"), _get("deadline"), _get("signature")
    safe_signature = ""
    if isinstance(signature, str) and len(signature) <= 128:
        try:
            signature.encode("ascii")
            safe_signature = signature
        except UnicodeEncodeError:
            safe_signature = ""
    return (
        source if isinstance(source, str) and len(source) <= MAX_RECEIVE_IDENTITY_CHARS else "unknown",
        operation if isinstance(operation, str) and len(operation) <= MAX_RECEIVE_IDENTITY_CHARS else "unknown",
        payload if isinstance(payload, Mapping) else {},
        deadline,
        safe_signature,
    )


def _validate_receive_envelope(envelope: Any) -> tuple[str, str, Mapping[str, Any], Any, str]:
    """Cheap shape validation only (fail-closed); payload NOT yet frozen
    and deadline NOT yet normalised: deadline parsing is deferred to
    ``receive`` after secret/policy checks, and its failures collapse
    to a generic auth refusal so unauthenticated callers cannot probe
    deadline parsing. A cheap bounds scan plus the bounded freeze run
    only for known, allowlisted sources.
    """
    if not isinstance(envelope, Mapping):
        raise ForeignEnvelopeError("foreign dispatch envelope is not a mapping")
    # Bounded key scan: a valid envelope has exactly len(RECEIVE_FIELDS)
    # keys, so stop at one past that instead of materialising a set of
    # an attacker-controlled mapping with millions of keys (pre-auth).
    fields: set[Any] = set()

    def overflows(key: Any) -> bool | None:
        fields.add(key)
        return True if len(fields) > len(RECEIVE_FIELDS) else None

    kernel.first(overflows, envelope.keys())
    if fields != RECEIVE_FIELDS:
        raise ForeignEnvelopeError(
            f"foreign dispatch envelope fields must be exactly {sorted(RECEIVE_FIELDS)}, "
            f"got {sorted(_safe_desc(f) for f in fields)}")
    source = envelope["source"]
    if not isinstance(source, str):
        raise ForeignEnvelopeError(f"foreign dispatch source must be a non-empty string, got {_safe_desc(source)}")
    if len(source) > MAX_RECEIVE_IDENTITY_CHARS:
        raise ForeignEnvelopeError(
            f"foreign dispatch source exceeds {MAX_RECEIVE_IDENTITY_CHARS} characters ({len(source)})")
    if not source.strip():
        raise ForeignEnvelopeError(f"foreign dispatch source must be a non-empty string, got {_safe_desc(source)}")
    _require_utf8_encodable(source, "source")
    operation = envelope["operation"]
    if not isinstance(operation, str):
        raise ForeignEnvelopeError(f"foreign dispatch operation must be a non-empty string, got {_safe_desc(operation)}")
    if len(operation) > MAX_RECEIVE_IDENTITY_CHARS:
        raise ForeignEnvelopeError(
            f"foreign dispatch operation exceeds {MAX_RECEIVE_IDENTITY_CHARS} characters ({len(operation)})")
    if not operation.strip():
        raise ForeignEnvelopeError(f"foreign dispatch operation must be a non-empty string, got {_safe_desc(operation)}")
    _require_utf8_encodable(operation, "operation")
    signature = envelope["signature"]
    if not isinstance(signature, str) or not signature or len(signature) > 128:
        raise ForeignEnvelopeError(f"foreign dispatch signature must be a non-empty string, got {_safe_desc(signature)}")
    try:
        signature.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ForeignEnvelopeError("foreign dispatch signature must be ASCII") from exc
    payload = envelope["payload"]
    if not isinstance(payload, Mapping):
        raise ForeignEnvelopeError("foreign dispatch payload must be a mapping")
    return source.strip(), operation.strip(), payload, envelope["deadline"], signature


class DurableReplayStore:
    """Shared/persisted replay store backed by a SQLite file.

    Every mutation commits immediately, and :meth:`claim` performs
    the seen-check + insert in one ``BEGIN IMMEDIATE`` transaction,
    so single-use holds across processes, replicas sharing the file,
    and restarts (a new store object on the same path sees prior
    signatures) — unlike a process-local ``dict`` guarded only by an
    in-process lock. ``ForeignReceiver`` requires this class (or any
    mapping providing an atomic ``claim``) unless the deployment
    explicitly opts into an ephemeral mapping. Implements the
    ``MutableMapping`` surface the receiver uses (``in``, ``len``,
    ``items``, ``pop``, item assignment).
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = str(path)
        parent = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False, timeout=30.0)
        self._conn.isolation_level = None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS foreign_replay "
                    "(signature TEXT PRIMARY KEY, deadline REAL NOT NULL)")
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def claim(self, signature: str, deadline: float, max_entries: int | None = None) -> bool:
        """Atomically insert ``signature``; False if already present.

        Raises ``SwarmError(E-CAPACITY)`` when ``max_entries`` live
        entries are already retained (never evicts a live entry)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT 1 FROM foreign_replay WHERE signature = ?", (signature,)).fetchone()
                if row is not None:
                    self._conn.execute("COMMIT")
                    return False
                if max_entries is not None:
                    count = self._conn.execute("SELECT COUNT(*) FROM foreign_replay").fetchone()[0]
                    if count >= max_entries:
                        self._conn.execute("ROLLBACK")
                        raise SwarmError(ErrorCode.E_CAPACITY,
                                         "ForeignReceiver: replay store capacity exhausted")
                self._conn.execute(
                    "INSERT INTO foreign_replay (signature, deadline) VALUES (?, ?)",
                    (signature, float(deadline)))
                self._conn.execute("COMMIT")
                return True
            except SwarmError:
                raise
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def prune(self, now: float) -> float:
        """Delete expired entries; return earliest retained deadline."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM foreign_replay WHERE deadline < ?", (float(now),))
                row = self._conn.execute("SELECT MIN(deadline) FROM foreign_replay").fetchone()
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return float(row[0]) if row and row[0] is not None else math.inf

    def __contains__(self, signature: object) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                found = self._conn.execute(
                    "SELECT 1 FROM foreign_replay WHERE signature = ?", (str(signature),)).fetchone() is not None
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return found

    def __getitem__(self, signature: str) -> float:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT deadline FROM foreign_replay WHERE signature = ?", (signature,)).fetchone()
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        if row is None:
            raise KeyError(signature)
        return float(row[0])

    def __setitem__(self, signature: str, deadline: float) -> None:
        # Mapping assignment must not silently no-op on an existing key
        # (claim() returns False there): upsert atomically instead, so
        # the new deadline is the one retained. Receiver admission uses
        # claim() directly, preserving insert-only single-use there.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO foreign_replay (signature, deadline) VALUES (?, ?) "
                    "ON CONFLICT(signature) DO UPDATE SET deadline = excluded.deadline",
                    (signature, float(deadline)))
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def __delitem__(self, signature: str) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute("DELETE FROM foreign_replay WHERE signature = ?", (signature,))
                deleted = cur.rowcount
                self._conn.execute("COMMIT" if deleted else "ROLLBACK")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        if deleted == 0:
            raise KeyError(signature)

    def pop(self, signature: str, default: Any = None) -> Any:
        # Single BEGIN IMMEDIATE transaction: get+delete must not race
        # another process's claim/prune between __getitem__ and __delitem__.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT deadline FROM foreign_replay WHERE signature = ?", (signature,)).fetchone()
                if row is not None:
                    self._conn.execute("DELETE FROM foreign_replay WHERE signature = ?", (signature,))
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return float(row[0]) if row is not None else default

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute("SELECT signature FROM foreign_replay").fetchall()
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return iter([r[0] for r in rows])

    def __len__(self) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                count = int(self._conn.execute("SELECT COUNT(*) FROM foreign_replay").fetchone()[0])
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return count

    def items(self) -> list[tuple[str, float]]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute("SELECT signature, deadline FROM foreign_replay").fetchall()
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return list(rows)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> DurableReplayStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class ForeignReceiver:
    """Receive foreign-dispatch envelopes and dispatch to an injected capability.

    ``allowed`` maps source → operations that source may invoke; it is copied
    and frozen at construction, so mutating the caller's mapping afterwards
    cannot widen policy. ``secrets`` maps every allowlisted source to its
    per-source HMAC secret (frozen likewise); it is REQUIRED — a receiver
    without per-source secrets cannot be constructed, so the caller-asserted
    ``source`` string alone never authorises dispatch. ``capability(operation,
    payload)`` is the ONLY authority the receive path can reach — passed in,
    never read from globals, environment, filesystem, or network; a capability
    accepting a third positional parameter also receives a cancellation
    ``threading.Event`` that is set when its dispatch times out. ``clock``
    defaults to :func:`time.time` (the ``RealmProfile`` injection pattern).
    """

    def __init__(
        self,
        *,
        allowed: Mapping[str, Collection[str]],
        capability: Callable[[str, Mapping[str, Any]], Any],
        secrets: Mapping[str, str | bytes] | None = None,
        clock: Callable[[], float] | None = None,
        max_deadline_s: float = MAX_DEADLINE_HORIZON_S,
        abandon_grace_s: float = 0.5,
        replay_store: Any = None,
        max_abandoned_workers: int = MAX_ABANDONED_WORKERS,
        max_replay_entries: int | None = None,
        allow_ephemeral_replay_store: bool = False,
    ) -> None:
        if not isinstance(allowed, Mapping):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: allowed must map source to operations")
        frozen: dict[str, frozenset[str]] = {}

        def allow_source(source: str, operations: Collection[str]) -> None:
            if not isinstance(source, str) or not source.strip():
                raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: allowlist source must be a non-empty string, got {_safe_desc(source)}")
            stripped_source = source.strip()
            if stripped_source in frozen:
                # Two keys differing only by surrounding whitespace would
                # silently overwrite each other in the frozen allowlist.
                raise SwarmError(ErrorCode.E_INPUT,
                                 f"ForeignReceiver: duplicate allowlist source after stripping whitespace: {_safe_desc(source)}")
            if isinstance(operations, (str, bytes)) or not isinstance(operations, Collection):
                raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: operations for {_safe_desc(source)} must be a collection of strings, got {_safe_desc(operations)}")

            def operation_name(operation: str) -> str:
                if not isinstance(operation, str) or not operation.strip():
                    raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: allowlisted operation must be a non-empty string, got {_safe_desc(operation)}")
                return operation.strip()

            frozen[stripped_source] = frozenset(operation_name(operation) for operation in operations)

        kernel.each_star(allow_source, allowed.items())
        if not callable(capability):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: capability must be callable")
        if clock is not None and not callable(clock):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: clock must be callable")

        def _finite_float(value: Any) -> float | None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            try:
                converted = float(value)
            except OverflowError:
                return None
            return converted if math.isfinite(converted) else None

        _max_deadline_f = _finite_float(max_deadline_s)
        if _max_deadline_f is None or _max_deadline_f <= 0:
            raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: max_deadline_s must be a positive finite number, got {_safe_desc(max_deadline_s)}")
        _abandon_grace_f = _finite_float(abandon_grace_s)
        if _abandon_grace_f is None or _abandon_grace_f < 0:
            raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: abandon_grace_s must be a non-negative finite number, got {_safe_desc(abandon_grace_s)}")
        if isinstance(max_abandoned_workers, bool) or not isinstance(max_abandoned_workers, int) or max_abandoned_workers < 0:
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: max_abandoned_workers must be a non-negative int")
        if max_replay_entries is None:
            max_replay_entries = MAX_REPLAY_ENTRIES
        if isinstance(max_replay_entries, bool) or not isinstance(max_replay_entries, int) or max_replay_entries <= 0:
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: max_replay_entries must be a positive int")
        if secrets is None or not isinstance(secrets, Mapping):
            raise SwarmError(ErrorCode.E_INPUT,
                             "ForeignReceiver: per-source secrets are required (unauthenticated dispatch is refused)")
        frozen_secrets: dict[str, bytes] = {}

        def add_secret(source: str, secret: str | bytes) -> None:
            if not isinstance(source, str) or not source.strip():
                raise SwarmError(ErrorCode.E_INPUT, f"ForeignReceiver: secret source must be a non-empty string, got {_safe_desc(source)}")
            stripped_source = source.strip()
            if stripped_source in frozen_secrets:
                raise SwarmError(ErrorCode.E_INPUT,
                                 f"ForeignReceiver: duplicate secret source after stripping whitespace: {_safe_desc(source)}")
            frozen_secrets[stripped_source] = _secret_bytes(secret)

        kernel.each_star(add_secret, secrets.items())
        if set(frozen_secrets) != set(frozen):
            raise SwarmError(ErrorCode.E_INPUT,
                             "ForeignReceiver: secrets must cover exactly the allowlisted sources "
                             f"(allowlisted={sorted(frozen)}, secret_for={sorted(frozen_secrets)})")
        if not isinstance(allow_ephemeral_replay_store, bool):
            raise SwarmError(ErrorCode.E_INPUT, "ForeignReceiver: allow_ephemeral_replay_store must be a bool")
        _durable = isinstance(replay_store, DurableReplayStore) or callable(getattr(replay_store, "claim", None))
        if replay_store is None or (not _durable and not isinstance(replay_store, MutableMapping)):
            raise SwarmError(ErrorCode.E_INPUT,
                             "ForeignReceiver: a replay_store is required "
                             "(single-use replay protection must be shared/persisted by the deployment; "
                             "use DurableReplayStore or a mapping with an atomic claim)")
        if not _durable and not allow_ephemeral_replay_store:
            # A plain in-process mapping is guarded only by a process-local
            # lock: a restart/replica with a fresh mapping would re-accept a
            # captured envelope. Persistence/shared atomicity is therefore
            # enforced here — durable store required unless the deployment
            # explicitly opts into ephemeral (single-process/test) storage.
            raise SwarmError(ErrorCode.E_INPUT,
                             "ForeignReceiver: replay_store must be a DurableReplayStore (or provide atomic claim) "
                             "so replay protection survives restarts/replicas; pass "
                             "allow_ephemeral_replay_store=True only for single-process/ephemeral use")
        self._allowed = frozen
        self._capability = capability
        self._secrets = frozen_secrets
        self._clock = clock if clock is not None else time.time
        self._max_deadline_s = float(max_deadline_s)
        self._accepts_cancel = _accepts_cancel_argument(capability)
        self._accepts_idempotency = _accepts_idempotency_argument(capability)
        self._active_worker: threading.Thread | None = None
        self._active_detached = False
        self._active_detached_at: float | None = None
        self._active_detached_monotonic: float | None = None
        # Logical idempotency keys of timed-out dispatches whose result was
        # discarded while the worker may still commit: key -> expiry (receiver clock).
        # Entries expire at deadline+max_deadline_s and are pruned at admission.
        self._timed_out_keys: dict[str, float] = {}
        self._timed_out_workers: dict[str, threading.Thread] = {}
        self._abandoned_workers: list[threading.Thread] = []
        self._max_abandoned_workers = max_abandoned_workers
        self._abandon_grace_s = float(abandon_grace_s)
        self._worker_lock = threading.Lock()
        # Single-use replay store: signature -> deadline. Only authenticated
        # envelopes are inserted; retention is capped at
        # ``max_replay_entries`` (fail-closed E-CAPACITY at the cap, never
        # evicting a live entry) and expired entries are pruned in an
        # amortized scan (see the admission block in ``receive``).
        # Replay store: required (validated above) — same mapping object
        # across instances/restarts, or a captured envelope replayed to a
        # fresh receiver would re-execute.
        self._seen_signatures: Any = replay_store
        self._max_replay_entries = max_replay_entries
        # Earliest retained deadline known to this instance; the full prune
        # scan runs only once `now` reaches it (or at capacity). 0.0 forces
        # one scan on first admission. Entries inserted by other instances
        # sharing the store with an earlier deadline only linger past their
        # deadline until this instance's next scan — memory delay, never a
        # replay opening (membership still blocks them).
        self._replay_next_prune_at = 0.0
        # Per-pair pre-auth buckets: (source, operation) -> [tokens, last_refill].
        self._preauth_buckets: dict[tuple[str, str], list[float]] = {}
        self._preauth_lock = threading.Lock()

    def _consume_preauth_token(self, key: tuple[str, str]) -> tuple[bool, tuple[str, str]]:
        """Charge ``key``; return (charged, effective_key). The effective
        key is the bucket actually charged (shared bucket when the table
        is full and no idle bucket can be evicted), so refunds match."""
        _presets = {_SHARED_UNKNOWN_PREAUTH_KEY, _MALFORMED_PREAUTH_KEY, _GLOBAL_PREAUTH_KEY}
        with self._preauth_lock:
            bucket = self._preauth_buckets.get(key)
            if bucket is None:
                if len(self._preauth_buckets) >= MAX_PREAUTH_BUCKETS:
                    # Evict the idlest non-preset bucket; rotating invented
                    # identities then cannot pin every new caller to the
                    # shared bucket, and the table stays bounded.
                    evictable = [k for k in self._preauth_buckets if k not in _presets]
                    if evictable:
                        oldest = min(evictable, key=lambda k: self._preauth_buckets[k][1])
                        del self._preauth_buckets[oldest]
                    else:
                        key = _SHARED_UNKNOWN_PREAUTH_KEY
                bucket = self._preauth_buckets.get(key)
                if bucket is None:
                    bucket = [float(PREAUTH_BURST_TOKENS), time.monotonic()]
                    self._preauth_buckets[key] = bucket
            now_t = time.monotonic()
            elapsed = max(0.0, now_t - bucket[1])
            bucket[1] = now_t
            bucket[0] = min(float(PREAUTH_BURST_TOKENS),
                            bucket[0] + elapsed * PREAUTH_REFILL_PER_S)
            if bucket[0] < 1.0:
                return False, key
            bucket[0] -= 1.0
            return True, key

    def _refund_preauth_token(self, key: tuple[str, str]) -> None:
        with self._preauth_lock:
            bucket = self._preauth_buckets.get(key)
            if bucket is not None:
                bucket[0] = min(float(PREAUTH_BURST_TOKENS), bucket[0] + 1.0)

    @staticmethod
    def _run_dummy_verification(secret: bytes, source: str, operation: str,
                                payload: Any, raw_deadline: Any, signature: str) -> None:
        """Full bounds+freeze+canonical+HMAC work under a dummy/real
        secret, discarding the verdict. Mirrors the known-pair
        pipeline so unknown/malformed refusals cost the same work as
        a known pair with a token (no pre-auth timing oracle for pair
        validity); every failure is swallowed into the same work."""
        try:
            deadline = _deadline_epoch(raw_deadline)
        except Exception:  # noqa: BLE001 - dummy work: fall back and continue
            deadline = 0
        try:
            _check_payload_bounds(payload if isinstance(payload, Mapping) else {})
            frozen = _freeze_json_like(payload if isinstance(payload, Mapping) else {}, "payload")
        except Exception:  # noqa: BLE001 - dummy work: same pipeline, inert payload
            frozen = {}
        try:
            message = _canonical_receive_message(source, operation, frozen, deadline)
            expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
        except Exception:  # noqa: BLE001 - dummy work
            expected = hmac.new(secret, b"foreign-dispatch-refusal", hashlib.sha256).hexdigest()
        safe_signature = ""
        if isinstance(signature, str) and len(signature) <= 128:
            try:
                signature.encode("ascii")
                safe_signature = signature
            except UnicodeEncodeError:
                safe_signature = ""
        try:
            hmac.compare_digest(expected, safe_signature)
        except TypeError:
            # Defence in depth: dummy work must never raise TypeError
            # instead of refusing, whatever signature shape arrived.
            hmac.compare_digest(expected, expected)

    def _now(self) -> float:
        try:
            now = float(self._clock())
        except (TypeError, ValueError, OverflowError) as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"ForeignReceiver: clock returned a non-numeric reading: {exc}") from exc
        if not math.isfinite(now):
            raise SwarmError(ErrorCode.E_INTERNAL, f"ForeignReceiver: clock returned a non-finite reading: {now!r}")
        return now

    def receive(self, envelope: Any, *, caller: str | None = None) -> dict[str, Any]:
        """Validate → authenticate → policy → deadline → dispatch (pinned order).

        ``caller`` is an optional transport-authenticated peer identity
        used only to key the pre-auth bucket per caller (see the
        PREAUTH constants); the claimed (source, operation) pair never
        keys a bucket that can starve a valid envelope for that pair.
        Refusals are typed and pre-dispatch (the capability is untouched).
        The capability runs on a daemon worker bounded by the deadline:
        on timeout cancel is set and ``E-TIMEOUT`` is raised promptly.
        A timed-out still-live worker blocks admission until
        ``abandon_grace_s`` has elapsed since detachment; only then may
        it be abandoned (not overwritten concurrently before grace),
        up to ``max_abandoned_workers`` live zombies. Beyond that cap
        admission blocks until a zombie exits, so a permanently hanging
        capability eventually blocks the receiver again rather than
        growing live workers without bound. A 2-arg capability receives
        no cancel and its zombie may still commit after timeout; the
        timed-out logical-key refusal below prevents re-executing that
        same logical dispatch, while abandonment lets other dispatches
        proceed after grace.
        For capabilities that cannot receive an
        idempotency key (<4 args), a fresh-deadline retry of the same
        logical dispatch after a discarded timeout is refused
        ``E-CAPACITY`` until the retained key expires (see
        ``_timed_out_keys``); 4-arg capabilities dedup via the key.
        ``BaseException`` faults are propagated/mapped on the caller thread.
        """
        # Every pre-authentication failure (malformed shape, unknown source,
        # non-allowlisted pair, deadline/bounds/freeze/canonical errors, bad
        # signature) collapses to ONE generic refusal, and the bounds/freeze/
        # canonical/HMAC work runs uniformly (dummy secret for unknown
        # sources) so an unauthenticated peer cannot enumerate valid pairs
        # or rules from error type/code/message, and known pairs are not
        # distinguishable by skipping that work.
        _refusal = "foreign dispatch refused: envelope is not authenticated"
        # Per-caller bucket key (never the claimed pair): transport caller
        # identity is hashed/bounded; absent caller -> shared bucket for
        # dummy work, and known-pair verification is never bucket-gated.
        _caller_key: tuple[str, str] | None = None
        if isinstance(caller, str) and len(caller) <= 1024 and caller.strip():
            _caller_key = ("caller", hashlib.sha256(caller.strip().encode("utf-8", "surrogatepass")).hexdigest()[:32])
        _dummy_key = _caller_key or _SHARED_UNKNOWN_PREAUTH_KEY
        _token_charged = False
        _bucket_key: tuple[str, str] = _caller_key or _GLOBAL_PREAUTH_KEY
        try:
            source, operation, raw_payload, raw_deadline, signature = _validate_receive_envelope(envelope)
        except ForeignEnvelopeError:
            # Uniform full dummy work on every refusal path (token state
            # must not be timing-visible); the bucket is accounting only.
            _charged, _ = self._consume_preauth_token(_caller_key or _MALFORMED_PREAUTH_KEY)
            if _charged:
                d_source, d_operation, d_payload, d_deadline, d_signature = _best_effort_fields(envelope)
                self._run_dummy_verification(_DUMMY_SECRET, d_source, d_operation,
                                             d_payload, d_deadline, d_signature)
            raise ForeignAuthError(_refusal) from None
        secret = self._secrets.get(source)
        known_pair = secret is not None and operation in self._allowed.get(source, frozenset())
        if not known_pair:
            _charged, _ = self._consume_preauth_token(_dummy_key)
            if _charged:
                self._run_dummy_verification(_DUMMY_SECRET, source, operation,
                                             raw_payload, raw_deadline, signature)
            raise ForeignAuthError(_refusal)
        # Charge the per-caller bucket when a transport caller is
        # supplied; for anonymous calls use a per-(source, operation)
        # surrogate bucket (never one shared global bucket an attacker
        # knowing one pair could drain to refuse every legitimate
        # anonymous envelope). The bucket is accounting only and never
        # gates verification/admission: refusing a legitimate envelope
        # pre-verification because bad-signature floods drained a
        # bucket is the availability regression this replaces, and a
        # cheap token-empty refusal would leak token/pair state via
        # timing. Per-envelope payload caps bound verification work;
        # transports must rate-limit call rate.
        _bucket_key = _caller_key or ("pair", hashlib.sha256(
            f"{source}\x00{operation}".encode("utf-8")).hexdigest()[:32])
        _token_charged, _bucket_key = self._consume_preauth_token(_bucket_key)
        if not _token_charged and _caller_key is not None:
            # Caller bucket empty: cheap generic refusal (no bounds/freeze/
            # HMAC work) so a flooding transport-authenticated caller cannot
            # force unlimited verification cost. Anonymous (caller=None)
            # calls are NEVER gated here: the per-pair bucket is accounting
            # only, otherwise a bad-signature flood would starve legitimate
            # anonymous envelopes for that pair indefinitely.
            raise ForeignAuthError(_refusal)
        if secret is None:
            raise ForeignAuthError(_refusal)
        try:
            deadline = _deadline_epoch(raw_deadline)
            _check_payload_bounds(raw_payload)
            payload = _freeze_json_like(raw_payload, "payload")
            expected = hmac.new(secret, _canonical_receive_message(source, operation, payload, deadline),
                                hashlib.sha256).hexdigest()
        except (ForeignEnvelopeError, RecursionError):
            dummy = hmac.new(secret, b"foreign-dispatch-refusal", hashlib.sha256).hexdigest()
            hmac.compare_digest(dummy, signature)
            raise ForeignAuthError(_refusal) from None
        if not hmac.compare_digest(expected, signature):
            raise ForeignAuthError(_refusal)
        # No refund here: the token is refunded only on actual
        # admission (below), so resubmitting a validly signed but
        # expired/replayed/capacity-refused envelope burns tokens
        # and degrades to cheap refusals instead of looping forever.
        now = self._now()
        if now > deadline:
            raise ForeignTimeoutError(
                f"foreign dispatch deadline expired for ({source!r}, {operation!r}): deadline {deadline!r} < now {now!r}")
        if deadline > now + self._max_deadline_s:
            raise ForeignTimeoutError(
                f"foreign dispatch deadline beyond receiver horizon for ({source!r}, {operation!r}): "
                f"deadline {deadline!r} exceeds now {now!r} + {self._max_deadline_s!r}s")
        cancel = threading.Event()
        outcome: dict[str, Any] = {}

        # Stable across a fresh-deadline retry (not the signature), so a
        # 4-arg capability honouring it can dedup a post-timeout retry.
        # <4-arg capabilities receive no key and cannot dedup: a retry
        # after a timed-out zombie exits may re-execute for them.
        idempotency_key = (_idempotency_key_for(source, operation, payload)
                           if self._accepts_idempotency else "")

        capability: Any = self._capability

        def _run() -> None:
            try:
                if self._accepts_idempotency:
                    outcome["result"] = capability(operation, copy.deepcopy(payload), cancel, idempotency_key)
                elif self._accepts_cancel:
                    outcome["result"] = capability(operation, copy.deepcopy(payload), cancel)
                else:
                    outcome["result"] = capability(operation, copy.deepcopy(payload))
            except BaseException as exc:  # noqa: BLE001 - re-raised/mapped on the caller thread below
                outcome["error"] = exc
            finally:
                # Completion timestamp sampled by the worker itself, so a
                # just-in-time completion is judged by when it finished,
                # not by a later caller-side clock read.
                try:
                    outcome["finished_at"] = self._now()
                except Exception:  # noqa: BLE001 - caller falls back to its own clock read
                    pass

        worker = threading.Thread(target=_run, daemon=True, name="foreign-dispatch-capability")
        # Atomic admission: check, reserve, and start under ONE lock hold.
        # Refuse while a worker is alive, and while a finished worker has
        # not yet been cleared by its owner (dead but not detached), so a
        # finishing dispatch cannot race the next admission. A timed-out
        # (detached) zombie blocks only while alive; once dead it is
        # overwritten here.
        # A hung capability (2-arg ones get no cancel event) blocks all
        # sources until it exits; it is never overwritten while alive,
        # so no concurrent dispatch can race its side effects.
        with _GLOBAL_REPLAY_LOCK, self._worker_lock:
            # Replay check FIRST (O(1) membership): refusing a seen
            # signature must not mutate worker accounting nor trigger
            # a store scan.
            if signature in self._seen_signatures:
                raise ForeignAuthError(_refusal)
            # Amortized prune + bounded retention: the full expired-entry
            # scan runs only once the earliest retained deadline has passed
            # or the store is at capacity — never O(n) per admission, which
            # a valid-secret flood of far-deadline entries could weaponise.
            # At capacity after pruning, refuse fail-closed (E-CAPACITY):
            # never evict a live entry (that would reopen replay) and never
            # grow the shared store without bound. The refused signature is
            # not consumed; it may be retried once expired entries prune.
            if len(self._seen_signatures) >= self._max_replay_entries or now >= self._replay_next_prune_at:
                next_deadline = math.inf
                try:
                    _seen_items = list(self._seen_signatures.items())
                except RuntimeError:
                    raise SwarmError(ErrorCode.E_CAPACITY,
                                     "ForeignReceiver: replay store changed during admission; refusing") from None

                def prune_or_schedule(seen_sig: str, seen_deadline: Any) -> None:
                    nonlocal next_deadline
                    try:
                        expired = seen_deadline < now
                    except TypeError:
                        return
                    if expired:
                        self._seen_signatures.pop(seen_sig, None)
                    elif isinstance(seen_deadline, (int, float)) and not isinstance(seen_deadline, bool) \
                            and seen_deadline < next_deadline:
                        next_deadline = float(seen_deadline)

                kernel.each_star(prune_or_schedule, _seen_items)
                self._replay_next_prune_at = next_deadline
            if len(self._seen_signatures) >= self._max_replay_entries:
                raise SwarmError(ErrorCode.E_CAPACITY,
                                 "ForeignReceiver: replay store capacity exhausted; "
                                 "refusing a concurrent dispatch that could race it")
            # A still-live worker is never abandoned/overwritten: refuse
            # BEFORE claim() so a claim refusal/exception mutates no
            # worker accounting and consumes no signature.
            _active = self._active_worker
            _pending_abandon: threading.Thread | None = None
            self._abandoned_workers = [w for w in self._abandoned_workers if w.is_alive()]
            if _active is not None and (_active.is_alive() or not self._active_detached):
                abandonable = False
                if _active.is_alive() and self._active_detached:
                    if self._active_detached_monotonic is not None:
                        abandonable = time.monotonic() - self._active_detached_monotonic >= self._abandon_grace_s
                    elif self._active_detached_at is not None:
                        abandonable = now - self._active_detached_at >= self._abandon_grace_s
                if abandonable and len(self._abandoned_workers) < self._max_abandoned_workers:
                    # Defer accounting until admission actually succeeds
                    # (below, after claim/timed-out checks): appending now
                    # would consume the slot even if claim() then refuses.
                    _pending_abandon = _active
                else:
                    raise SwarmError(ErrorCode.E_CAPACITY,
                                     "ForeignReceiver: a previous capability is still running; "
                                     "refusing a concurrent dispatch that could race it")
            # <4-arg capabilities cannot dedup a discarded-timeout retry
            # themselves: refuse that logical dispatch permanently
            # (at-most-once). Any arity: refuse while its timed-out
            # zombie is still alive (fresh-deadline retry race).
            _logical_key = _idempotency_key_for(source, operation, payload)
            kernel.each(self._timed_out_workers.__delitem__,
                        [k for k, w in self._timed_out_workers.items() if not w.is_alive()])
            kernel.each(self._timed_out_keys.__delitem__,
                        [k for k, exp in self._timed_out_keys.items() if exp <= now])
            if _logical_key in self._timed_out_workers:
                raise SwarmError(ErrorCode.E_CAPACITY,
                                 "ForeignReceiver: identical dispatch already timed out and its worker "
                                 "may still commit; refusing a retry that could duplicate side effects")
            if not self._accepts_idempotency and _logical_key in self._timed_out_keys:
                raise SwarmError(ErrorCode.E_CAPACITY,
                                 "ForeignReceiver: identical dispatch already timed out with a discarded "
                                 "result; refusing a fresh-deadline retry that could duplicate its side effects")
            # (Live-worker refusal above runs before claim().)
            # Consume signature atomically at admission: durable stores use
            # atomic claim (cross-process), mappings use setitem under lock.
            _claim = getattr(self._seen_signatures, "claim", None)
            if callable(_claim):
                try:
                    _claimed = _claim(signature, float(deadline), self._max_replay_entries)
                except TypeError:
                    _claimed = _claim(signature, float(deadline))
                if not _claimed:
                    raise ForeignAuthError(_refusal)
            else:
                self._seen_signatures[signature] = float(deadline)
            if float(deadline) < self._replay_next_prune_at:
                self._replay_next_prune_at = float(deadline)
            if _pending_abandon is not None:
                self._abandoned_workers.append(_pending_abandon)
            self._active_worker = worker
            self._active_detached = False
            self._active_detached_at = None
            self._active_detached_monotonic = None
            try:
                worker.start()
            except RuntimeError as exc:
                self._seen_signatures.pop(signature, None)
                if self._active_worker is worker:
                    self._active_worker = None
                    self._active_detached = False
                    self._active_detached_at = None
                raise SwarmError(ErrorCode.E_INTERNAL, f"ForeignReceiver: could not start capability worker: {exc}") from exc
            if _token_charged:
                self._refund_preauth_token(_bucket_key)
        try:
            remaining = deadline - now
            slice_s = min(max(remaining, 0.001), 0.05)

            def supervise(watched: threading.Thread) -> threading.Thread | kernel.Land[None]:
                if not watched.is_alive():
                    return kernel.Land(None)
                watched.join(timeout=slice_s)
                if not watched.is_alive():
                    return kernel.Land(None)
                checked = self._now()
                if checked > deadline:
                    cancel.set()
                    watched.join(timeout=0.05)
                    if not watched.is_alive():
                        return kernel.Land(None)
                    finished_at_boundary = False
                    with self._worker_lock:
                        if self._active_worker is worker:
                            if not worker.is_alive():
                                # Finished between the unlocked check and lock
                                # acquisition: clear atomically (never mark a
                                # dead worker detached); let finished_at judge it.
                                self._active_worker = None
                                self._active_detached = False
                                self._active_detached_at = None
                                finished_at_boundary = True
                            else:
                                self._active_detached = True
                                self._active_detached_monotonic = time.monotonic()
                                try:
                                    self._active_detached_at = self._now()
                                except Exception:  # noqa: BLE001
                                    self._active_detached_at = float(checked)
                                # Signature retained until deadline: a
                                # timed-out zombie may still side-effect,
                                # so verbatim replay must stay refused.
                    if finished_at_boundary:
                        return kernel.Land(None)
                    raise ForeignTimeoutError(
                        f"foreign dispatch deadline expired for ({source!r}, {operation!r}): "
                        f"capability did not return before deadline {deadline!r} (now {checked!r})")
                return watched

            kernel.drive(supervise, worker)
            with self._worker_lock:
                try:
                    finished = outcome.get("finished_at")
                    if finished is None:
                        finished = self._now()
                finally:
                    if self._active_worker is worker:
                        self._active_worker = None
                        self._active_detached = False
                        self._active_detached_at = None
            if finished > deadline:
                cancel.set()
                raise ForeignTimeoutError(
                    f"foreign dispatch deadline expired for ({source!r}, {operation!r}): "
                    f"capability returned after deadline {deadline!r} (now {finished!r}); result discarded")
        except BaseException as _exc:
            # finally-style cleanup: detach/record a discarded-result worker.
            with self._worker_lock:
                if isinstance(_exc, ForeignTimeoutError) or worker.is_alive():
                    try:
                        _tk = _idempotency_key_for(source, operation, payload)
                        self._timed_out_workers[_tk] = worker
                        self._timed_out_keys[_tk] = float(deadline) + self._max_deadline_s
                    except Exception:  # noqa: BLE001
                        pass
                if self._active_worker is worker:
                    if worker.is_alive():
                        self._active_detached = True
                        self._active_detached_monotonic = time.monotonic()
                        if self._active_detached_at is None:
                            try:
                                self._active_detached_at = self._now()
                            except Exception:  # noqa: BLE001
                                self._active_detached_at = float(now)
                    else:
                        self._active_worker = None
                        self._active_detached = False
                        self._active_detached_at = None
            raise
        if "error" in outcome:
            # Signature retained until deadline (single-use on all paths):
            # a faulting capability may have partially side-effected, so
            # record its logical key exactly like a discarded timeout:
            # a fresh-deadline retry must not re-execute a partial effect
            # (permanent refusal for <4-arg capabilities, key dedup otherwise).
            error = outcome["error"]
            with self._worker_lock:
                _tk = _idempotency_key_for(source, operation, payload)
                self._timed_out_workers[_tk] = worker
                self._timed_out_keys[_tk] = float(deadline) + self._max_deadline_s
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise error
            if isinstance(error, SwarmError):
                raise error
            raise SwarmError(
                ErrorCode.E_INTERNAL,
                f"foreign dispatch capability fault for operation {operation!r}: {error}") from error
        if "result" not in outcome:
            raise SwarmError(ErrorCode.E_INTERNAL,
                             f"foreign dispatch capability for operation {operation!r} ended without a result")
        return {"source": source, "operation": operation, "status": "completed", "result": outcome.get("result")}


class DeferredRealmReceiver:
    """Fail-closed stand-in until the Realm-side receiver is deployed (UNKNOWN-02)."""

    def receive(self, envelope: Any) -> dict[str, Any]:
        raise ForeignDeferredError(
            "Realm foreign-dispatch receiver is deferred (DECISION-D10, UNKNOWN-02: "
            "external Realm repo is not in this workspace); inject a capability into "
            "ForeignReceiver, or deploy the Realm-side receiver in a later unit")
