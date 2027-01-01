"""Per-PR merge leases (fencing tokens) and post-merge verification.

A lease fences concurrent merge attempts: every new holder gets a strictly larger fencing token,
a stale token can never validate, release or prepare a merge, and an expired lease can be taken
over only with a new token. ``prepare_merge`` refuses unless the gate decision allows it (or a
single flake re-run is due), the PR is mergeable and fresh, and the lease token is current.
"""
from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass
from itertools import starmap
from pathlib import Path
from typing import Any, Sequence

from .atomic_file import write_text_atomic
from .errors import ErrorCode, SwarmError
from .merge_gate import ALLOWED_CONCLUSIONS, CheckResult, MergeDecision

__all__ = [
    "Lease",
    "MergeLeaseStore",
    "STRATEGIES",
    "prepare_merge",
    "verify_post_merge",
]

STRATEGIES = frozenset({"squash", "merge", "rebase"})


@dataclass(frozen=True)
class Lease:
    """One active (or expired) per-PR merge lease."""

    pr_number: int
    holder: str
    fencing_token: int
    expires_at: float


class MergeLeaseStore:
    """File-backed atomic per-PR lease store with monotonic fencing tokens."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._leases: dict[int, Lease] = {}
        self._next_token = 1
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt merge lease store {self._path}: {exc}") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("leases"), dict):
            raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt merge lease store {self._path}: missing leases map")
        if raw.get("version") != 1:
            raise SwarmError(
                ErrorCode.E_INTERNAL,
                f"corrupt merge lease store {self._path}: unsupported version {raw.get('version')!r}",
            )
        next_token = raw.get("next_token")
        if isinstance(next_token, bool) or not isinstance(next_token, int) or next_token < 1:
            raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt merge lease store {self._path}: bad next_token")

        def parse_lease(key: Any, value: Any) -> Lease:
            if not isinstance(value, dict):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt merge lease store {self._path}: bad lease {key!r}")
            try:
                pr = int(key)
                holder = value["holder"]
                token = value["fencing_token"]
                expires = value["expires_at"]
            except (ValueError, KeyError, TypeError) as exc:
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt merge lease store {self._path}: {exc}") from exc
            if (
                not isinstance(holder, str)
                or not holder
                or isinstance(token, bool)
                or not isinstance(token, int)
                or isinstance(expires, bool)
                or not isinstance(expires, (int, float))
            ):
                raise SwarmError(ErrorCode.E_INTERNAL, f"corrupt merge lease store {self._path}: malformed lease")
            return Lease(pr_number=pr, holder=holder, fencing_token=token, expires_at=float(expires))

        leases = {lease.pr_number: lease for lease in starmap(parse_lease, raw["leases"].items())}
        highest_token = max((lease.fencing_token for lease in leases.values()), default=0)
        self._leases = leases
        self._next_token = max(next_token, highest_token + 1)

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "next_token": self._next_token,
            "leases": {
                str(pr): {
                    "pr_number": lease.pr_number,
                    "holder": lease.holder,
                    "fencing_token": lease.fencing_token,
                    "expires_at": lease.expires_at,
                }
                for pr, lease in sorted(self._leases.items())
            },
        }
        write_text_atomic(self._path, json.dumps(payload, sort_keys=True, indent=2) + "\n")

    def acquire(
        self,
        pr_number: int,
        holder: str,
        *,
        ttl_s: float = 600.0,
        now: float | None = None,
    ) -> Lease:
        """Acquire or renew the lease for `pr_number`; a different active holder is refused."""
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number < 1:
            raise SwarmError(ErrorCode.E_INPUT, f"pr_number must be a positive integer, got {pr_number!r}")
        cleaned_holder = holder.strip() if isinstance(holder, str) else ""
        if not cleaned_holder:
            raise SwarmError(ErrorCode.E_INPUT, "lease holder must be non-empty")
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not math.isfinite(ttl_s) or ttl_s <= 0:
            raise SwarmError(ErrorCode.E_INPUT, f"ttl_s must be a positive finite number, got {ttl_s!r}")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            existing = self._leases.get(pr_number)
            active = existing is not None and existing.expires_at > stamp
            if active and existing is not None:
                if existing.holder != cleaned_holder:
                    raise SwarmError(
                        ErrorCode.E_CONTRACT,
                        f"merge lease held by {existing.holder} for pr {pr_number}",
                        pr_number=pr_number,
                        holder=existing.holder,
                    )
                lease = Lease(
                    pr_number=pr_number,
                    holder=cleaned_holder,
                    fencing_token=existing.fencing_token,
                    expires_at=stamp + float(ttl_s),
                )
            else:
                token = self._next_token
                self._next_token += 1
                lease = Lease(
                    pr_number=pr_number,
                    holder=cleaned_holder,
                    fencing_token=token,
                    expires_at=stamp + float(ttl_s),
                )
            self._leases[pr_number] = lease
            self._save()
            return lease

    def release(self, pr_number: int, token: int, *, now: float | None = None) -> None:
        """Release a lease only when `token` is the current holder's fencing token."""
        _ = now
        with self._lock:
            current = self._leases.get(pr_number)
            if current is None or current.fencing_token != token:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"merge lease fencing token mismatch for pr {pr_number}",
                    pr_number=pr_number,
                    token=token,
                )
            del self._leases[pr_number]
            self._save()

    def validate(self, pr_number: int, token: int, *, now: float | None = None) -> bool:
        """True only for the current, unexpired token of `pr_number`."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            current = self._leases.get(pr_number)
            return current is not None and current.fencing_token == token and current.expires_at > stamp

    def current(self, pr_number: int, *, now: float | None = None) -> Lease | None:
        """The active lease for `pr_number`, or None when absent/expired."""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            lease = self._leases.get(pr_number)
            if lease is None or lease.expires_at <= stamp:
                return None
            return lease


def prepare_merge(
    store: MergeLeaseStore,
    *,
    pr_number: int,
    lease_token: int,
    decision: MergeDecision,
    strategy: str = "squash",
    mergeable: bool = True,
    branch_fresh: bool = True,
    flake_reruns_used: int = 0,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate the lease and gate decision and return a deterministic merge action plan."""
    if strategy not in STRATEGIES:
        raise SwarmError(ErrorCode.E_CONTRACT, f"invalid merge strategy {strategy!r}; expected one of {sorted(STRATEGIES)}")
    if not store.validate(pr_number, lease_token, now=now):
        raise SwarmError(ErrorCode.E_CONTRACT, f"merge lease token {lease_token} is stale or not held for pr {pr_number}")
    if not mergeable:
        raise SwarmError(ErrorCode.E_POLICY, f"pr {pr_number} is not mergeable")
    if not branch_fresh:
        raise SwarmError(ErrorCode.E_POLICY, f"pr {pr_number} branch is not fresh against the base branch")
    revert = f"Revert PR #{pr_number} merge"
    if decision.flake_rerun_allowed and flake_reruns_used == 0:
        return {
            "pr": pr_number,
            "strategy": strategy,
            "fencing_token": lease_token,
            "rerun_flake": True,
            "post_merge_verify": [],
            "revert_commit": revert,
        }
    if decision.flake_rerun_allowed and flake_reruns_used >= 1:
        raise SwarmError(ErrorCode.E_POLICY, f"flake rerun already used for pr {pr_number}")
    if not decision.allowed:
        detail = "; ".join(decision.reasons) if decision.reasons else "gate not open"
        raise SwarmError(ErrorCode.E_POLICY, f"merge gate closed for pr {pr_number}: {detail}")
    return {
        "pr": pr_number,
        "strategy": strategy,
        "fencing_token": lease_token,
        "rerun_flake": False,
        "post_merge_verify": ["build", "required_checks"],
        "revert_commit": revert,
    }


def verify_post_merge(
    plan: dict[str, Any],
    required_checks: Sequence[str],
    checks: Sequence[CheckResult],
) -> dict[str, Any]:
    """Verify main build + required checks after merge; on failure request the recorded revert."""
    by_name = {check.name: check for check in checks}

    def failure(name: str) -> str | None:
        result = by_name.get(name)
        if result is None:
            return f"required check missing: {name}"
        if result.status != "completed":
            return f"required check pending: {name} ({result.status})"
        if (result.conclusion or "").strip().lower() not in ALLOWED_CONCLUSIONS:
            return f"required check failed: {name} ({result.conclusion})"
        return None

    reasons = [reason for name in required_checks if (reason := failure(name)) is not None]
    ok = len(reasons) == 0
    return {
        "ok": ok,
        "reasons": reasons,
        "action": "none" if ok else "revert",
        "revert_commit": plan.get("revert_commit"),
    }
