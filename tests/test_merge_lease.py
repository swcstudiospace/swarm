"""Merge lease fencing tokens, prepare_merge refusals and post-merge verification/revert."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.merge_gate import CheckResult, MergeDecision, MuseVerdict, evaluate_merge_gate
from swarm.merge_lease import Lease, MergeLeaseStore, prepare_merge, verify_post_merge


def _allowed_decision() -> MergeDecision:
    return evaluate_merge_gate(
        required_checks=["test"],
        checks=[CheckResult("test", "completed", "success")],
        muse=MuseVerdict(score=5, findings=[]),
    )


def _failing_decision() -> MergeDecision:
    return evaluate_merge_gate(
        required_checks=["test"],
        checks=[CheckResult("test", "completed", "failure")],
        muse=MuseVerdict(score=5, findings=[]),
    )


def test_lease_fencing_tokens_and_takeover(tmp_path: Path) -> None:
    store = MergeLeaseStore(tmp_path / "leases.json")
    lease = store.acquire(161, "alice", ttl_s=100.0, now=1000.0)
    assert isinstance(lease, Lease)
    assert lease.fencing_token == 1
    assert lease.expires_at == 1100.0
    assert store.validate(161, 1, now=1050.0) is True
    assert store.current(161, now=1050.0) == lease
    assert store.validate(161, 99, now=1050.0) is False

    # Another holder cannot steal an active lease.
    with pytest.raises(SwarmError) as excinfo:
        store.acquire(161, "bob", ttl_s=100.0, now=1050.0)
    assert excinfo.value.code is ErrorCode.E_CONTRACT

    # Same holder renewal keeps the fencing token and extends expiry.
    renewed = store.acquire(161, "alice", ttl_s=50.0, now=1050.0)
    assert renewed.fencing_token == 1
    assert renewed.expires_at == 1100.0

    # After expiry a new holder gets a strictly larger token; the stale token is fenced out.
    assert store.current(161, now=1200.0) is None
    assert store.validate(161, 1, now=1200.0) is False
    taken = store.acquire(161, "bob", ttl_s=100.0, now=1201.0)
    assert taken.fencing_token == 2
    with pytest.raises(SwarmError) as excinfo:
        store.release(161, 1, now=1250.0)
    assert excinfo.value.code is ErrorCode.E_CONTRACT
    assert store.validate(161, 2, now=1250.0) is True
    store.release(161, 2, now=1260.0)
    assert store.current(161, now=1261.0) is None

    # Tokens are monotonic across PRs and survive restart.
    other = store.acquire(162, "alice", ttl_s=100.0, now=1300.0)
    assert other.fencing_token == 3
    reopened = MergeLeaseStore(tmp_path / "leases.json")
    assert reopened.current(162, now=1310.0) == other
    assert reopened.acquire(163, "carol", ttl_s=10.0, now=1320.0).fencing_token == 4


def test_lease_validation_and_corrupt_store(tmp_path: Path) -> None:
    store = MergeLeaseStore(tmp_path / "leases.json")
    for args in [(0, "alice"), (1, "  ")]:
        with pytest.raises(SwarmError) as excinfo:
            store.acquire(args[0], args[1])
        assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        store.acquire(1, "alice", ttl_s=0.0)
    assert excinfo.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as excinfo:
        store.release(1, 1)
    assert excinfo.value.code is ErrorCode.E_CONTRACT

    corrupt = tmp_path / "bad.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        MergeLeaseStore(corrupt)
    assert excinfo.value.code is ErrorCode.E_INTERNAL


def test_prepare_merge_refusals_and_plans(tmp_path: Path) -> None:
    store = MergeLeaseStore(tmp_path / "leases.json")
    lease = store.acquire(161, "alice", ttl_s=600.0, now=1000.0)
    allowed = _allowed_decision()
    plan = prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=allowed, now=1010.0)
    assert plan == {
        "pr": 161,
        "strategy": "squash",
        "fencing_token": lease.fencing_token,
        "rerun_flake": False,
        "post_merge_verify": ["build", "required_checks"],
        "revert_commit": "Revert PR #161 merge",
    }

    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=allowed, strategy="octopus", now=1010.0)
    assert excinfo.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=161, lease_token=999, decision=allowed, now=1010.0)
    assert excinfo.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=allowed, mergeable=False, now=1010.0)
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=allowed, branch_fresh=False, now=1010.0)
    assert excinfo.value.code is ErrorCode.E_POLICY

    # Stale lease after expiry fences prepare_merge too.
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=allowed, now=9999.0)
    assert excinfo.value.code is ErrorCode.E_CONTRACT

    # A gate-closed decision with no flake allowance is refused with its reasons.
    fresh = store.acquire(162, "bob", ttl_s=600.0, now=2000.0)
    blocked = evaluate_merge_gate(
        required_checks=["test"],
        checks=[CheckResult("test", "in_progress", None)],
        muse=MuseVerdict(score=5, findings=[]),
    )
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(store, pr_number=162, lease_token=fresh.fencing_token, decision=blocked, now=2010.0)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert "required check pending: test (in_progress)" in str(excinfo.value)

    # A failing check decision is allowed once as a flake rerun, then refused.
    failing = _failing_decision()
    rerun = prepare_merge(
        store, pr_number=162, lease_token=fresh.fencing_token, decision=failing, flake_reruns_used=0, now=2010.0
    )
    assert rerun["rerun_flake"] is True
    assert rerun["post_merge_verify"] == []
    with pytest.raises(SwarmError) as excinfo:
        prepare_merge(
            store, pr_number=162, lease_token=fresh.fencing_token, decision=failing, flake_reruns_used=1, now=2010.0
        )
    assert excinfo.value.code is ErrorCode.E_POLICY


def test_verify_post_merge_ok_and_revert(tmp_path: Path) -> None:
    store = MergeLeaseStore(tmp_path / "leases.json")
    lease = store.acquire(161, "alice", ttl_s=600.0, now=1000.0)
    plan = prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=_allowed_decision(), now=1010.0)
    ok = verify_post_merge(
        plan,
        ["test", "rust"],
        [CheckResult("test", "completed", "success"), CheckResult("rust", "completed", "neutral")],
    )
    assert ok == {"ok": True, "reasons": [], "action": "none", "revert_commit": "Revert PR #161 merge"}

    revert = verify_post_merge(plan, ["test"], [CheckResult("test", "completed", "failure")])
    assert revert["ok"] is False
    assert revert["action"] == "revert"
    assert revert["revert_commit"] == "Revert PR #161 merge"
    assert any("required check failed: test" in reason for reason in revert["reasons"])

    missing = verify_post_merge(plan, ["test", "rust"], [CheckResult("test", "completed", "success")])
    assert missing["ok"] is False
    assert any("required check missing: rust" in reason for reason in missing["reasons"])


def test_lease_store_rejects_bad_version_and_keeps_tokens_monotonic(tmp_path: Path) -> None:
    path = tmp_path / "leases.json"
    path.write_text(json.dumps({"version": 2, "leases": {}, "next_token": 1}), encoding="utf-8")
    with pytest.raises(SwarmError) as excinfo:
        MergeLeaseStore(path)
    assert excinfo.value.code is ErrorCode.E_INTERNAL

    path.write_text(
        json.dumps(
            {
                "version": 1,
                "next_token": 1,
                "leases": {
                    "7": {
                        "pr_number": 7,
                        "holder": "alice",
                        "fencing_token": 4,
                        "expires_at": 100.0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    store = MergeLeaseStore(path)
    lease = store.acquire(8, "bob", ttl_s=10.0, now=1.0)
    assert lease.fencing_token == 5
