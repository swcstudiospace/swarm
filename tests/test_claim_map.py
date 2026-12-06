"""Claim-map conformance: the index always wins (X4).

Covers PLAN §X4 for ``swarm/claim_map.py``: the map reflects index lease
holders, a forged/stale entry never produces a claim the index does not
hold, and any disagreement resolves to the index. No substrate, no I/O.
"""

from types import SimpleNamespace

from swarm.claim_map import ClaimMap, normalize_holder


def test_map_reflects_index_holders():
    holders = {
        "t1": {"lease_id": "L1", "holder": {"session": "s1"}, "expires_at": "e1"},
        "t2": SimpleNamespace(task_id="t2", lease_id="L2", session_id="s2", expires_at=None),
        "t3": "L3",
        "t4": None,  # unheld in the index: no entry
    }
    view = ClaimMap.build(holders)

    assert len(view) == 3
    assert view.lookup("t1") is not None and view.lookup("t1").lease_id == "L1"
    assert view.lookup("t2") is not None and view.lookup("t2").lease_id == "L2"
    assert view.lookup("t3") is not None and view.lookup("t3").lease_id == "L3"
    assert view.lookup("t4") is None
    assert "t4" not in view


def test_forged_stale_entry_never_produces_unheld_claim():
    view = ClaimMap.build({"t1": {"lease_id": "L1"}})
    # Forged read-speed entry for a node the index does not hold.
    view.reflect({"t1": {"lease_id": "L1"}, "t2": {"lease_id": "FORGED"}})

    # The index holds no t2: the forged entry must not read as a claim,
    # and contact with the index evicts it immediately.
    assert view.is_held("t2", None) is False
    assert view.lookup("t2") is None
    assert view.resolve("t2", None) is None

    # A stale lease id for a held node likewise never passes, even when the
    # caller names the forged lease id.
    assert view.is_held("t1", {"lease_id": "L1"}, lease_id="FORGED") is False
    # The losing entry is replaced by the index truth, not kept.
    assert view.lookup("t1") is not None and view.lookup("t1").lease_id == "L1"


def test_disagreement_resolves_to_index():
    view = ClaimMap.build({"t1": {"lease_id": "L-old"}})

    # Holder changed in the index: resolve returns the index entry and the
    # map follows it.
    truth = view.resolve("t1", {"lease_id": "L-new"})
    assert truth is not None and truth.lease_id == "L-new"
    assert view.lookup("t1") is not None and view.lookup("t1").lease_id == "L-new"
    assert view.is_held("t1", {"lease_id": "L-new"}) is True
    assert view.is_held("t1", {"lease_id": "L-new"}, lease_id="L-new") is True

    # Released in the index: resolve drops the entry and reports unheld.
    assert view.resolve("t1", None) is None
    assert view.lookup("t1") is None
    assert view.is_held("t1", None) is False


def test_no_new_write_surface():
    # Claims land only via the existing index path: the map exposes reads
    # and view maintenance, never a claim/release/complete/hold surface.
    for name in ("claim", "acquire", "release", "complete", "hold", "grant", "steal"):
        assert not hasattr(ClaimMap, name), name


def test_normalize_holder_shapes():
    assert normalize_holder("t1", None) is None
    assert normalize_holder("t1", {"lease_id": ""}) is None
    assert normalize_holder("t1", {"lease_id": "L1"}).lease_id == "L1"
    lease_like = SimpleNamespace(task_id="t9", lease_id="L9", session_id="s9")
    entry = normalize_holder("t9", lease_like)
    assert entry is not None and (entry.lease_id, entry.node_id) == ("L9", "t9")
