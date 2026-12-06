"""Read-speed claim map over index lease holders (X4).

Store law: the cache is a view, never a record. The index (the substrate
graph lease state written only through ``substrate_lease.claim_node`` /
``LeaseBridge.acquire`` and its heartbeat/release/complete calls) is the
only truth about who holds a node.

Conformance rule: a map entry disagreeing with the index loses immediately
and can never yield a claim the index does not hold.

This module is a per-process view only:

- it builds its entries from index lease holders (``reflect``/``build``);
- it performs no ``graph_claim`` / ``graph_release`` / ``graph_complete`` /
  ``graph_heartbeat`` calls and writes to no store; claims land ONLY via
  the existing index path (``substrate_lease`` claim paths, read here as
  plain data, never invoked);
- every authoritative question (``resolve`` / ``is_held``) takes the index
  entry for the node and the index wins on any disagreement: a stale or
  forged map entry is evicted and never reported as held.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

__all__ = ["CONFORMANCE", "MapEntry", "ClaimMap", "normalize_holder"]

#: The conformance rule, stated once so code and tests pin the same words.
CONFORMANCE = "a map entry disagreeing with the index loses immediately and can never yield a claim the index does not hold"


@dataclass(frozen=True)
class MapEntry:
    """One node's holder as seen by the map: who the index says holds it."""

    node_id: str
    lease_id: str
    holder: Any | None = None
    expires_at: str | None = None


def normalize_holder(node_id: str, holder: Any) -> MapEntry | None:
    """Normalize one index holder value to a map entry (None stays unheld).

    Accepts the holder shapes ``substrate_lease`` produces, read as data:

    - ``None`` (or a falsy ``lease_id``) means the index holds nothing;
    - a ``MapEntry`` passes through when its ``node_id`` matches;
    - a ``Lease``-like object (``task_id``/``node_id`` + ``lease_id``
      attributes) contributes its holder/session attributes when present;
    - a ``dict`` contributes ``lease_id`` (or ``leaseId``) plus any
      ``holder``/``session``/``agent`` and ``expires_at``/``expiresAt`` keys;
    - a bare ``str`` is a lease id with no further holder detail.
    """
    if holder is None:
        return None
    if isinstance(holder, MapEntry):
        return (
            holder
            if holder.node_id == node_id
            else MapEntry(
                node_id=node_id,
                lease_id=holder.lease_id,
                holder=holder.holder,
                expires_at=holder.expires_at,
            )
        )
    lease_id: Any = None
    detail: Any | None = None
    expires_at: Any | None = None
    if isinstance(holder, str):
        lease_id = holder
    elif isinstance(holder, Mapping):
        lease_id = holder.get("lease_id", holder.get("leaseId"))
        detail = holder.get("holder", holder.get("session", holder.get("agent")))
        expires_at = holder.get("expires_at", holder.get("expiresAt"))
        if detail is None and lease_id is not None:
            # A holder dict without a nested holder block still describes
            # who holds the node; keep the remaining keys as the detail so
            # two different holders never normalize equal by accident.
            detail = {k: v for k, v in holder.items() if k not in ("lease_id", "leaseId")}
            if not detail:
                detail = None
    else:
        lease_id = getattr(holder, "lease_id", None)
        if lease_id is None:
            lease_id = getattr(holder, "leaseId", None)
        detail = getattr(holder, "holder", None)
        if detail is None:
            detail = getattr(holder, "session_id", getattr(holder, "session", None))
        if detail is None:
            detail = getattr(holder, "agent_id", getattr(holder, "agent", None))
        expires_at = getattr(holder, "expires_at", getattr(holder, "expiresAt", None))
    if not isinstance(lease_id, str) or not lease_id:
        return None
    return MapEntry(
        node_id=node_id,
        lease_id=lease_id,
        holder=detail,
        expires_at=expires_at if isinstance(expires_at, str) else None,
    )


class ClaimMap:
    """Read-speed map built from index lease holders. No write path.

    The map answers ``lookup`` from memory (fast, possibly stale, never
    authoritative). Any decision goes through ``resolve`` or ``is_held``
    with the index entry for that node, and the index wins every
    disagreement: the stale entry is evicted on the spot.
    """

    def __init__(self) -> None:
        self._entries: dict[str, MapEntry] = {}

    @classmethod
    def build(cls, holders: Mapping[str, Any]) -> ClaimMap:
        """Build a map from one snapshot of index lease holders."""
        view = cls()
        view.reflect(holders)
        return view

    def reflect(self, holders: Mapping[str, Any]) -> list[str]:
        """Replace the map contents with normalized index holders.

        Returns the node ids now present. ``None``/unheld values leave no
        entry, so the map mirrors exactly the held set of the snapshot.
        """
        entries: dict[str, MapEntry] = {}
        for node_id, holder in holders.items():
            entry = normalize_holder(node_id, holder)
            if entry is not None:
                entries[node_id] = entry
        self._entries = entries
        return sorted(self._entries)

    def lookup(self, node_id: str) -> MapEntry | None:
        """Map-only read: fast and possibly stale. Never authoritative.

        A non-None return means only "the map last saw the index holding
        this"; proving the hold requires ``resolve``/``is_held`` with the
        index entry.
        """
        return self._entries.get(node_id)

    def resolve(self, node_id: str, index_holder: Any) -> MapEntry | None:
        """Resolve one node to the index truth, evicting disagreement.

        The index entry wins: when it is unheld the map entry (if any) is
        dropped and ``None`` is returned; when it is held the map entry is
        replaced with it and the index entry is returned. A forged or stale
        map entry therefore never survives contact with the index.
        """
        truth = normalize_holder(node_id, index_holder)
        if truth is None:
            self._entries.pop(node_id, None)
            return None
        self._entries[node_id] = truth
        return truth

    def is_held(self, node_id: str, index_holder: Any, lease_id: str | None = None) -> bool:
        """True only when the index holds the node (and ``lease_id``, if given).

        The map entry is consulted for nothing except eviction: on any
        disagreement with the index the stale entry is dropped and ``False``
        is returned, so a forged/stale entry can never yield a claim the
        index does not hold.
        """
        truth = normalize_holder(node_id, index_holder)
        if truth is None:
            # Index unheld: a map entry disagreeing with the index loses now.
            self._entries.pop(node_id, None)
            return False
        if self._entries.get(node_id) != truth:
            # Stale map entry: replace it with the truth before answering.
            self._entries[node_id] = truth
        if lease_id is not None and truth.lease_id != lease_id:
            return False
        return True

    def __contains__(self, node_id: object) -> bool:
        return node_id in self._entries

    def __len__(self) -> int:
        return len(self._entries)
