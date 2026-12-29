"""Client side of the fleet features a dispatch passes through: CF-SWARM-18 handover, CF-SWARM-20 region leases and
CF-SWARM-22 fair share.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from ..claims import EXCLUSIVE, parse_claims
from .remote import Remote

def _unique(prefix: str) -> str:
    """`prefix.token` capped at 128 chars with the token intact: truncating the tail would
    cut the random part first and let long prefixes collide onto one server record."""
    token = uuid.uuid4().hex[:8]
    full = f"{prefix}.{token}" if prefix else token
    return full if len(full) <= 128 else f"{full[:119]}-{token}"


#: Without the shared store and before any `share` answer: half the server's default ceiling.
DEFAULT_LOCAL_CEILING = 4
REGION_TTL_S = 600
MAX_REGIONS = 50
HANDOVER_TOKENS = 4000


@dataclass
class FairShare:
    """One provider ticket per dispatch. Unreachable store: the host limits itself to a reduced ceiling."""

    remote: Remote
    host: str
    project: str
    provider: str
    ttl_s: int
    local_ceiling: int = DEFAULT_LOCAL_CEILING
    tickets: dict[str, str] = field(default_factory=dict)  # task -> granted ticket
    pending: dict[str, str] = field(default_factory=dict)  # task -> ticket still queued on the server
    local: set[str] = field(default_factory=set)

    def admit(self, task_id: str, *, running: int) -> str | None:
        """Why the task must wait, or None."""
        ticket = self.tickets.get(task_id) or self.pending.get(task_id) or _unique(f"{self.host}.{task_id}")
        reply = self.remote.create("CF-SWARM-22", {
            "ticketId": ticket, "project": self.project, "host": self.host, "provider": self.provider,
            "ttlSeconds": max(30, min(86_400, self.ttl_s))})
        if reply.status == "down":
            if task_id in self.local:
                return None
            held = max(running, len(self.local) + len(self.tickets))
            if held >= self.local_ceiling:
                return f"fairshare:local-ceiling:{self.local_ceiling}"
            self.local.add(task_id)
            return None
        if reply.status == "refused":
            return "fairshare:refused"
        self._learn()
        # a create answers with the record as it was before the server acted on it: read what it became
        current = self.remote.get("CF-SWARM-22", ticket)
        state = (current.record if current.ok else reply.record).get("state")
        self.tickets.pop(task_id, None)
        self.pending.pop(task_id, None)
        if state == "granted":
            self.tickets[task_id] = ticket
            return None
        if state != "returned":
            self.pending[task_id] = ticket
        return f"fairshare:{state}"

    def _learn(self) -> None:
        import time
        if time.monotonic() - getattr(self, "_learned_at", 0.0) < 60:
            return
        self._learned_at = time.monotonic()
        got = self.remote.query("CF-SWARM-22", "share", {"provider": self.provider})
        ceiling = (got.body.get("result") or {}).get("localFallbackCeiling") if got.ok else None
        if isinstance(ceiling, int) and ceiling > 0:
            self.local_ceiling = ceiling

    def release(self, task_id: str) -> None:
        """Return a granted slot. A ticket still queued stays, so the task keeps its place."""
        self.local.discard(task_id)
        ticket = self.tickets.pop(task_id, None)
        if ticket is not None:
            self.remote.act("CF-SWARM-22", ticket, "return")


def write_prefixes(task: dict[str, Any]) -> list[str]:
    """The literal directory prefix of each exclusive claim: what a remote host must not write at the same time."""
    try:
        claims = parse_claims(task["notes_json"])
    except ValueError:
        return []
    return sorted({_literal(c.pattern) for c in claims if c.mode == EXCLUSIVE})


def _literal(pattern: str) -> str:
    head, star, _tail = pattern.partition("*")
    return (head.rpartition("/")[0] if star else head).rstrip("/")


def _widen(prefixes: list[str]) -> list[str]:
    """Fold the deepest prefixes into their parents until one lease request holds them all: widened, never dropped,
    so every claimed path stays covered."""
    if len(prefixes) <= MAX_REGIONS:
        return prefixes
    deepest = max(p.count("/") for p in prefixes)
    return _widen(sorted({p.rpartition("/")[0] if p.count("/") == deepest else p for p in prefixes}))


@dataclass
class Regions:
    """Fleet-wide write leases for the paths a task claims. An unreachable store refuses no local work."""

    remote: Remote
    host: str
    repo: str
    leases: dict[str, tuple[str, str]] = field(default_factory=dict)  # task -> (lease key, holder session)
    waiting: dict[str, str] = field(default_factory=dict)  # task -> request id still queued on the server

    def admit(self, task: dict[str, Any], session_id: str, agent: str) -> str | None:
        task_id = str(task["task_id"])
        prefixes = write_prefixes(task)
        if not prefixes:
            return None
        request = self.waiting.get(task_id) or _unique(task_id)
        reply = self.remote.create("CF-SWARM-20", {
            "taskId": request, "sessionId": session_id, "host": self.host, "repo": self.repo,
            "regions": [{"pathPrefix": p, "mode": "write"} for p in _widen(prefixes)], "ttlSeconds": REGION_TTL_S}, agent)
        if reply.status == "refused":
            # The server judged this request and said no: defer like FairShare, never write without the lease.
            return "region:refused"
        if not reply.ok:
            return "region:unavailable"  # fail closed: a write lease is never granted on no answer
        if not reply.record.get("key"):
            return "region:unknown"
        current = self.remote.get("CF-SWARM-20", str(reply.record.get("key")), agent)
        record = current.record if current.ok else reply.record
        key, state = str(record.get("key")), record.get("state")
        if state == "held":
            self.waiting.pop(task_id, None)
            self.leases[task_id] = (key, session_id)
            return None
        if state in ("released", "expired"):
            self.waiting.pop(task_id, None)
        else:
            self.waiting[task_id] = request
        return f"region:{state}"

    def beat(self, task_id: str, agent: str, graph_id: str | None) -> None:
        """A holder's ledger event is its heartbeat: without one the server expires the lease."""
        held = self.leases.get(task_id)
        if held is not None:
            self.remote.publish("swarm.region.heartbeat", f"region lease of {task_id} is held", {"lease": held[0]},
                                agent=agent, graph_id=graph_id, session_id=held[1])

    def release(self, task_id: str, agent: str) -> None:
        held = self.leases.pop(task_id, None)
        if held is not None:
            self.remote.act("CF-SWARM-20", held[0], "release", agent=agent)


def node_of(remote: Remote, graph_id: str, node_id: str, agent: str) -> dict[str, Any]:
    nodes = remote.tool("graph_get", {"graph_id": graph_id}, agent).body.get("nodes")
    found = next((n for n in nodes or [] if isinstance(n, dict) and n.get("node_id") == node_id), None)
    return found or {}


def package_handover(remote: Remote, graph_id: str, task_id: str, agent: str, session_id: str, note: str) -> str | None:
    """Offer this attempt's context to whoever claims the node next. Only the current lease holder may."""
    epoch = node_of(remote, graph_id, task_id, agent).get("lease_epoch")
    if not isinstance(epoch, int):
        return None
    reply = remote.create("CF-SWARM-18", {
        "graphId": graph_id, "nodeId": task_id, "fromSessionId": session_id, "leaseEpoch": epoch,
        "note": note[:4000] or "no note was left", "budgetTokens": HANDOVER_TOKENS}, agent)
    return str(reply.record.get("key")) if reply.ok else None


def handover_context(remote: Remote, graph_id: str, task_id: str, agent: str) -> str:
    """The prompt section for a successor, or "" when nothing is offered to it."""
    offered = remote.find("CF-SWARM-18", f"{graph_id}/{task_id}:", ["offered", "accepted"], agent)
    if not offered:
        return ""
    latest = max(offered, key=lambda r: str(r.get("createdAt", "")))
    key = str(latest.get("key"))
    if latest.get("state") == "offered":
        remote.act("CF-SWARM-18", key, "accept", agent=agent)
    got = remote.query("CF-SWARM-18", "window", {"key": key}, agent)
    window = got.body.get("result") if got.ok else None
    if not isinstance(window, dict) or not window.get("allowed"):
        return ""
    items = "\n".join(f"- {item.get('text', '')}" for item in window.get("items", []) if isinstance(item, dict))
    # Bounded: the server budgets the window, but the prompt section stays capped here
    # whatever it returns, so a huge window cannot bloat every successor prompt.
    return "\n".join(part for part in (
        "\n## Handover from the previous worker", str(window.get("note", "")), str(window.get("notice") or ""), items) if part)[:16_000]
