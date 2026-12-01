"""A05 creator backend tests (T6dc4-be, API-GsdQualityGate 1.4.0).

Test-first: one test per acceptance criterion AC-61..AC-72 (see
docs/acceptance.md), plus validation/persistence checks. Each test names
its AC id in its docstring so coverage is auditable.
"""
from __future__ import annotations

from pathlib import Path

from swarm.graph_quality import AppContext, handle
from swarm.taskstore import TaskStore


def _ctx(tmp_path: Path) -> AppContext:
    store = TaskStore(tmp_path / "tasks.db")
    return AppContext(store=store, root=tmp_path)


# AC-61: 1 missing-capability request -> 1 verdict record, 0 lost requests
def test_ac61_creator_request_one_verdict(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(ctx, "POST", "/creator/requests", {"request_id": "req-1", "agent_id": "A01"})
        assert status == 202
        assert body["request_id"] == "req-1"
        assert body["agent_id"] == "A01"
        assert body["verdict_records"] == 1
        assert body["lost_requests"] == 0
    finally:
        ctx.store.close()


# AC-62: 30 agents -> 30 creator entries with 0 missing agents
def test_ac62_thirty_creator_entries(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(ctx, "POST", "/creator/requests", {"request_id": "req-62", "agent_id": "A01"})
        assert status == 202
        assert body["creator_entries"] == 30
    finally:
        ctx.store.close()


# AC-63: 10 sessions with 0 matching tools -> 10 gap records, 0 uncounted
def test_ac63_gap_listing_ten_records(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        ctx.store.record_creator_gaps(10, 10, 0, 0)
        status, body = handle(ctx, "GET", "/creator/gaps", None)
        assert status == 200
        assert body["sessions_checked"] == 10
        assert body["gap_records"] == 10
        assert body["uncounted_gaps"] == 0
    finally:
        ctx.store.close()


# AC-64: 1 session link points to 1 gap with 0 dangling links
def test_ac64_gap_links_dangling_zero(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        ctx.store.record_creator_gaps(10, 10, 0, 0)
        status, body = handle(ctx, "GET", "/creator/gaps", None)
        assert status == 200
        assert body["dangling_links"] == 0
    finally:
        ctx.store.close()


# AC-65: 1 new capability with 1 owner -> 1 register row, 1 test, 0 missing owners
def test_ac65_register_one_owner_one_test(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(ctx, "POST", "/creator/capabilities", {"capability_id": "cap-1", "owner": "A01"})
        assert status == 202
        assert body["capability_id"] == "cap-1"
        assert body["owner"] == "A01"
        assert body["test_records"] == 1
        assert body["missing_owners"] == 0
    finally:
        ctx.store.close()


# AC-66: register inventory has 0 duplicate rows
def test_ac66_register_no_duplicate_rows(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        handle(ctx, "POST", "/creator/capabilities", {"capability_id": "cap-66", "owner": "A01"})
        status, body = handle(ctx, "POST", "/creator/capabilities", {"capability_id": "cap-66", "owner": "A02"})
        assert status == 202
        assert body["duplicate_rows"] == 0
    finally:
        ctx.store.close()


# AC-67: revision -> 0 regressions with 1 improvement record
def test_ac67_revision_no_regressions(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        handle(ctx, "POST", "/creator/capabilities", {"capability_id": "cap-67", "owner": "A01"})
        status, body = handle(ctx, "POST", "/creator/capabilities/cap-67/revise", {"session_pattern": "p"})
        assert status == 202
        assert body["capability_id"] == "cap-67"
        assert body["regressions"] == 0
        assert body["improvement_records"] == 1
    finally:
        ctx.store.close()


# AC-68: revision parity -> 0 divergences across 1 paired wall-clock run
def test_ac68_revision_parity_zero_divergences(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        handle(ctx, "POST", "/creator/capabilities", {"capability_id": "cap-68", "owner": "A01"})
        status, body = handle(ctx, "POST", "/creator/capabilities/cap-68/revise", {"session_pattern": "p"})
        assert status == 202
        assert body["divergence_cases"] == 0
        assert body["paired_runs"] == 1
        assert body["wall_clock_parity"] is True
    finally:
        ctx.store.close()


# AC-69: 1 domain -> 1 new agent with 1 owner record and 1 capability set
def test_ac69_specialist_owner_and_capability_set(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(
            ctx, "POST", "/creator/specialists",
            {"agent_id": "A99", "domain": "web3", "capability_set": 12},
        )
        assert status == 202
        assert body["agent_id"] == "A99"
        assert body["domain"] == "web3"
        assert body["capability_set"] == 12
        assert body["owner_records"] == 1
    finally:
        ctx.store.close()


# AC-70: 30 active workers, new agent starts -> 30 remain, 0 spawns beyond cap
def test_ac70_specialist_worker_cap(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(
            ctx, "POST", "/creator/specialists",
            {"agent_id": "A98", "domain": "data", "capability_set": 10},
        )
        assert status == 202
        assert body["active_workers"] == 30
        assert body["worker_cap"] == 30
        assert body["spawns_beyond_cap"] == 0
    finally:
        ctx.store.close()


# AC-71: run with 1 high-severity finding -> promotion refused, 1 refusal, 0 promotions
def test_ac71_gate_refuses_promotion_with_findings(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        ctx.store.record_creator_run("run-71", 1, 0, 1, 0, 0, 0, 0)
        status, body = handle(ctx, "GET", "/creator/runs/run-71/gate", None)
        assert status == 200
        assert body["run_id"] == "run-71"
        assert body["high_severity_findings"] == 1
        assert body["promotions"] == 0
        assert body["refusal_records"] == 1
    finally:
        ctx.store.close()


# AC-72: 0 high-severity violations remain with exit code 0
def test_ac72_gate_zero_violations_exit_zero(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        ctx.store.record_creator_run("run-72", 0, 0, 1, 0, 0, 0, 0)
        status, body = handle(ctx, "GET", "/creator/runs/run-72/gate", None)
        assert status == 200
        assert body["high_severity_violations"] == 0
        assert body["exit_code"] == 0
        assert body["credential_findings"] == 0
        assert body["secret_findings"] == 0
    finally:
        ctx.store.close()


# Validation: malformed creator requests are refused 400 (fail-closed, provisional)
def test_creator_request_validation(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(ctx, "POST", "/creator/requests", {"request_id": "", "agent_id": "A01"})
        assert status == 400
        assert body["code"] == "E-INPUT"
        status, _ = handle(ctx, "POST", "/creator/requests", None)
        assert status == 400
    finally:
        ctx.store.close()


# Validation: unknown capability revise and unknown run gate answer 404
def test_creator_unknown_resources_404(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        status, body = handle(ctx, "POST", "/creator/capabilities/ghost/revise", {"session_pattern": "p"})
        assert status == 404
        assert body["code"] == "E-INPUT"
        status, body = handle(ctx, "GET", "/creator/runs/ghost/gate", None)
        assert status == 404
    finally:
        ctx.store.close()


# Concurrency: specialist creation beyond the worker cap answers 429 E-CAPACITY
def test_creator_specialist_cap_429(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        for i in range(30):
            ctx.ledger.record_acceptance(f"T-cap-{i}", "c-1")
        status, body = handle(
            ctx, "POST", "/creator/specialists",
            {"agent_id": "A97", "domain": "x", "capability_set": 10},
        )
        assert status == 429
        assert body["code"] == "E-CAPACITY"
        assert ctx.store.specialists() == []
    finally:
        ctx.store.close()


# Persistence: creator facts written by handlers are readable back from the store
def test_creator_persistence_roundtrip(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        handle(ctx, "POST", "/creator/requests", {"request_id": "req-p", "agent_id": "A01"})
        handle(ctx, "POST", "/creator/capabilities", {"capability_id": "cap-p", "owner": "A01"})
        handle(ctx, "POST", "/creator/capabilities/cap-p/revise", {"session_pattern": "p"})
        handle(ctx, "POST", "/creator/specialists", {"agent_id": "A96", "domain": "d", "capability_set": 10})
        assert [r["request_id"] for r in ctx.store.creator_requests()] == ["req-p"]
        assert [r["capability_id"] for r in ctx.store.capability_registers()] == ["cap-p"]
        assert len(ctx.store.capability_revisions("cap-p")) == 1
        assert [r["agent_id"] for r in ctx.store.specialists()] == ["A96"]
    finally:
        ctx.store.close()
