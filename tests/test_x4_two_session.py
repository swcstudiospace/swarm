"""X4 two-session coordination witness (SIMULATION -- no live fabric).

One fixture test with two controller objects over ONE shared fixture index
store (an in-memory truth dict plus a holder dict, read through counting
closures -- no substrate, no I/O, no live sessions):

- controller A reads the frontier through ``frontier_cache`` and gets a
  cached gen-N view hit with zero index calls;
- a fixture write bumps the shared store to gen-N+1 and teaches the
  process generation the way a sibling index read would;
- controller B's next read, still offering the cached gen-N entry (now
  stale and carrying a forged node), is index-true
  (``generation-mismatch``) at the cost of exactly one index re-read;
- both controllers claim disjoint frontier nodes through ``ClaimMap``,
  with every write going through the shared holder dict (the index path);
- a forged stale entry injected on A's side never yields an unheld claim.

The test fails if either controller reads stale-after-bump (a ``view``
source, or a forged node in ``fabric_ready``, after the bump) or claims
from forgery (any held answer for a node the index does not hold).
"""

from __future__ import annotations

from typing import Any

import pytest

from swarm import frontier_cache
from swarm.claim_map import ClaimMap

try:  # Absent sibling map means "cache up" (fail-open); isolate when present.
    from swarm import store_capabilities
except Exception:  # pragma: no cover - defensive, never in the fixture path
    store_capabilities = None  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _isolated_state():
    frontier_cache.reset()
    if store_capabilities is not None:
        store_capabilities.reset()
    yield
    frontier_cache.reset()
    if store_capabilities is not None:
        store_capabilities.reset()


class _Controller:
    """One simulated session over the shared fixture index store."""

    def __init__(
        self,
        name: str,
        graph_id: str,
        index_truth: dict[str, Any],
        index_holders: dict[str, Any],
        index_calls: list[int],
    ) -> None:
        self.name = name
        self._graph_id = graph_id
        self._truth = index_truth
        self._holders = index_holders
        self._calls = index_calls
        self.map = ClaimMap.build(index_holders)

    def read_frontier(self, view_entry: Any, local_ready: list[str]) -> dict[str, Any]:
        calls = self._calls
        truth = self._truth

        def _index_fetch() -> dict[str, Any]:
            calls.append(1)
            return dict(truth)

        return frontier_cache.read(
            self._graph_id,
            list(local_ready),
            view_fetch=lambda: view_entry,
            index_fetch=_index_fetch,
        )

    def claim(self, node_id: str, lease_id: str) -> Any:
        """Claim through the index path: the fixture store is the writer."""
        self._holders[node_id] = {"lease_id": lease_id}
        return self.map.resolve(node_id, self._holders[node_id])


def test_two_sessions_share_index_truth_across_bump_and_claims():
    """Two simulated sessions: one cached view, one bump, disjoint claims."""
    graph_id = "g2x"
    gen_n = 7
    index_truth: dict[str, Any] = {
        "generation": gen_n,
        "fabric_ready": ["node-a", "node-b"],
    }
    index_holders: dict[str, Any] = {}
    index_calls: list[int] = []

    # The process already learned gen-N from an earlier index truth.
    frontier_cache.note_generation(graph_id, gen_n)

    ctrl_a = _Controller("a", graph_id, index_truth, index_holders, index_calls)
    ctrl_b = _Controller("b", graph_id, index_truth, index_holders, index_calls)
    local_ready = ["node-a", "node-b"]

    # 1. A gets the cached gen-N view with zero index reads.
    first = ctrl_a.read_frontier(
        {"generation": gen_n, "fabric_ready": ["node-b", "node-a"]},
        local_ready,
    )
    assert first["source"] == "view"
    assert first["degraded"] is False
    assert first["cache_reason"] == "view-hit"
    assert first["generation"] == gen_n
    assert first["fabric_ready"] == ["node-a", "node-b"]
    assert index_calls == []

    # 2. A fixture write bumps the shared store; the process learns gen-N+1
    # the way a sibling index read teaches it (cf. note_generation).
    index_truth["generation"] = gen_n + 1
    index_truth["fabric_ready"] = ["node-a", "node-b", "node-c"]
    frontier_cache.note_generation(graph_id, gen_n + 1)

    # 3. B's next read still offers the cached gen-N entry (now stale, and
    # carrying a forged node): it must go index-true, exactly one re-read.
    stale = {
        "generation": gen_n,
        "fabric_ready": ["node-a", "node-b", "forged-node"],
    }
    second = ctrl_b.read_frontier(stale, local_ready)
    assert second["source"] == "index", "B read stale-after-bump from the view"
    assert second["degraded"] is True
    assert second["cache_reason"] == "generation-mismatch"
    assert second["generation"] == gen_n + 1
    assert second["fabric_ready"] == ["node-a", "node-b", "node-c"]
    assert "forged-node" not in second["fabric_ready"]
    assert frontier_cache.CACHE_DEGRADED in second["degradations"]
    assert index_calls == [1], "the bump must force exactly one index re-read"

    # A refreshed view hits again with no further index read.
    third = ctrl_a.read_frontier(
        {"generation": gen_n + 1, "fabric_ready": ["node-a", "node-b"]},
        local_ready,
    )
    assert third["source"] == "view"
    assert index_calls == [1]

    # 4. Disjoint claims through the claim map (index-path writes only).
    truth_a = ctrl_a.claim("node-a", "L-A")
    truth_b = ctrl_b.claim("node-b", "L-B")
    assert truth_a is not None and truth_a.lease_id == "L-A"
    assert truth_b is not None and truth_b.lease_id == "L-B"
    assert truth_a.node_id != truth_b.node_id
    assert truth_a.lease_id != truth_b.lease_id
    assert ctrl_a.map.is_held("node-a", index_holders["node-a"], lease_id="L-A") is True
    assert ctrl_b.map.is_held("node-b", index_holders["node-b"], lease_id="L-B") is True
    # Neither lease holds the other's node ...
    assert ctrl_a.map.is_held("node-b", index_holders["node-b"], lease_id="L-A") is False
    assert ctrl_b.map.is_held("node-a", index_holders["node-a"], lease_id="L-B") is False
    # ... while both sides see the shared index truth for both nodes.
    assert ctrl_a.map.is_held("node-b", index_holders["node-b"]) is True
    assert ctrl_b.map.is_held("node-a", index_holders["node-a"]) is True

    # 5. A forged stale entry on A's side never yields an unheld claim.
    ctrl_a.map.reflect({**index_holders, "forged-node": {"lease_id": "FORGED"}})
    assert ctrl_a.map.is_held("forged-node", None) is False
    assert ctrl_a.map.lookup("forged-node") is None
    assert ctrl_a.map.resolve("forged-node", None) is None
    assert "forged-node" not in index_holders
    assert ctrl_a.map.is_held("node-a", index_holders["node-a"], lease_id="FORGED") is False
    assert ctrl_a.map.lookup("node-a") is not None
    assert ctrl_a.map.lookup("node-a").lease_id == "L-A"

    assert index_calls == [1]
    assert frontier_cache.current_generation(graph_id) == gen_n + 1
