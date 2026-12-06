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

import json
import os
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


def clamp_ttl(ttl_s: Any) -> int:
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
