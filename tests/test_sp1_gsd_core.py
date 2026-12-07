"""SP-1 gsd_core profile tests.

Loaded via importlib so lanes creating swarm/profiles/__init__.py do not
race. Each test gets its own state_dir (runlog), never the repo .swarm.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
def _load(name, relpath):
    import swarm.profiles  # noqa: F401  parent packages present (SP __init__ already landed)
    qualified = "swarm.profiles.gsd_core"
    spec = importlib.util.spec_from_file_location(qualified, REPO / relpath)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "swarm.profiles"
    sys.modules[qualified] = mod
    spec.loader.exec_module(mod)
    return mod
gsd = _load("sp1_gsd_core_under_test", "swarm/profiles/gsd_core.py")

PLAN_TEXT = """# Test plan

## Step 1 Setup
- AC: database file exists
- [ ] packages installed

## Step 2 Build
AC: build completes
"""

BLOCKING_PLAN = """# Blocking plan

## Step 1 Work
- AC: evidence must be non-empty
"""

X1_PLAN = """# X1 PLAN — Store-aware degradation

## Discuss (locked)
- Source: INTEROPERABILITY program prompt §X1; Fabric W1 (check_frontier, fabric-absent line) and W7 (span tee) landed; W6 waiting taxonomy exists.
- Store roles (law): Timescale=index, Greptime=ledger, Dragonfly/Redis=cache only, Hindsight=memory, LightRAG=docs recall (currently down — live fixture), TEI=embeddings, devnet=anchor.

- Dependency named: Substrate store-health/capability surface (health gate 4B/4C). Swarm consumes graph_health reply per-store states when present; otherwise derives per-function state from its own call outcomes (mcp_call_outcome). No fork of Substrate work.

## Design
- New module swarm/store_capabilities.py (sole owner of the map):
  - FUNCTIONS = (index,ledger,cache,memory,docs,embeddings,anchor), states up/degraded/down/unknown.
  - refresh(env, health_reply=None): parse graph_health reply per-store states when present; else unknown.
  - report_outcome(function, ok, kind): failure signals update that function's state; success recovers toward up.
  - for_planning() / labels for orch_status + handover.
- Tee spool: when ledger down, tee() spools locally with ledger-pending marks; drain_spool() posts + reconciles on recovery.
- Consumers: fabric.check_frontier reports WHICH function unavailable; recall.fetch_pack serves stale-marked packs when memory/docs down; orch_status + bar render capability state; handover records degradations used.

## Tests (new files, per unit)
- tests/test_store_capabilities.py: map parse from health reply; outcome-driven transitions; no-hot-poll.
- Tee spool tests (extend tests/test_substrate_tee.py fixtures or new file — owner decides, one file): ledger-down spools with marks; recovery drains with reconciliation marks.
- Consumer tests: per-store kill fixtures — run completes with exactly declared degradations; handover lists them; frontier line names the function.
- LightRAG-down live fixture: docs recall degrades to Hindsight-only with the mark.

## Acceptance
Per prompt §X1 Done: real run during the current LightRAG outage shows per-function degradation in its handover. CI green; PR to main, Greptile skip recorded.
"""


@pytest.fixture
def state_dir(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    return d


def _executor_ok(unit, attempt):
    return {"output": "done", "guard_seen": unit["guard_text"]}


def test_guard_text_is_plan_criteria(state_dir):
    out = gsd.run_profile(PLAN_TEXT, _executor_ok, lambda u, e, a: "PASS", state_dir=str(state_dir))
    by_step = {r["step"]: r for r in out["steps"]}
    assert by_step["1"]["guard_text"] == "AC: database file exists\npackages installed"
    assert by_step["1"]["guard_basis"] == "criteria-lines"
    assert by_step["1"]["guarded"] is True
    assert by_step["1"]["final_state"] == "STEP_VERIFIED"
    assert by_step["1"]["states"][:2] == ["STEP_PENDING", "STEP_GUARDED"]
    assert by_step["2"]["guard_text"] == "AC: build completes"


def test_step_without_criteria_recorded_unguarded(state_dir):
    plan = "# P\n\n## Step 1 No criteria\nJust free text.\n"
    out = gsd.run_profile(plan, _executor_ok, lambda u, e, a: "PASS", state_dir=str(state_dir))
    assert out["steps"][0]["guarded"] is False
    assert out["steps"][0]["guard_basis"] == "none"


def test_bounded_rework_then_verified(state_dir):
    calls = {"n": 0}

    def flaky(unit, attempt):
        calls["n"] += 1
        return {"attempt": attempt}

    def checker(unit, evidence, attempt):
        return "PASS" if attempt >= 3 else {"verdict": "FAIL", "findings": ["not yet"]}

    out = gsd.run_profile(BLOCKING_PLAN, flaky, checker, max_rework=2, state_dir=str(state_dir))
    step = out["steps"][0]
    assert step["final_state"] == "STEP_VERIFIED"
    assert step["loop_count"] == 2
    assert step["attempts"] == 3
    assert step["states"].count("STEP_REWORK_QUEUED") == 2
    assert calls["n"] == 3
    # loop count visible in the trace
    reworks = [t for t in step["trace"] if t.get("state") == "STEP_REWORK_QUEUED"]
    assert len(reworks) == 2


def test_rework_bound_exceeded_fails_no_infinite_loop(state_dir):
    calls = {"n": 0}

    def ex(unit, attempt):
        calls["n"] += 1
        return {"error": "boom"}

    def checker(unit, evidence, attempt):
        return {"verdict": "FAIL", "findings": ["still bad"]}

    out = gsd.run_profile(BLOCKING_PLAN, ex, checker, max_rework=2, state_dir=str(state_dir))
    step = out["steps"][0]
    assert step["final_state"] == "STEP_FAILED"
    assert step["states"].count("STEP_REWORK_QUEUED") == 2
    assert step["states"][-1] == "STEP_FAILED"
    assert calls["n"] == 3  # 1 initial + 2 bounded reworks, never more
    assert out["complete"] is False


def test_ledger_seq_citations_verify(state_dir):
    from swarm.ledger_gates import RunlogLedgerVerifier

    out = gsd.run_profile(PLAN_TEXT, _executor_ok, lambda u, e, a: True, state_dir=str(state_dir))
    verifier = RunlogLedgerVerifier(state_dir=str(state_dir))
    for step in out["steps"]:
        assert step["seqs"] == sorted(step["seqs"])
        for citation in step["citations"]:
            assert isinstance(citation["seq"], int)
            assert citation["ledger"] == "runlog"
            outcome = verifier.verify(citation)
            assert outcome["status"] == "verified", outcome
    # X6 gate-evidence shape over the proof bundle
    assert out["gate_evidence"]["source"] == "ledger"
    assert out["gate_evidence"]["refs"], out["gate_evidence"]


def test_real_plan_x1_end_to_end_with_checker_rework(state_dir, tmp_path):
    plan_path = tmp_path / "X1-PLAN.md"
    plan_path.write_text(X1_PLAN, encoding="utf-8")

    def executor(unit, attempt):
        if attempt == 1:
            return {}  # empty evidence: the checker must fail this
        return {"step": unit["id"], "evidence": "real run output"}

    def checker(unit, evidence, attempt):
        if not evidence.get("evidence"):
            return {"verdict": "FAIL", "findings": ["no evidence on attempt 1"]}
        assert unit["guard_text"], f"guard missing for {unit['id']}"
        return "PASS"

    out = gsd.run_profile(
        plan_path, executor, checker, max_rework=2,
        correlation_id="sp1-x1-acceptance", state_dir=str(state_dir),
    )
    assert out["derived"] is True  # X1 headings carry no parseable step ids
    assert len(out["steps"]) >= 3
    assert out["complete"] is True
    for step in out["steps"]:
        assert step["attempts"] == 2
        assert step["loop_count"] == 1
        assert step["final_state"] == "STEP_VERIFIED"
        assert "STEP_REWORK_QUEUED" in step["states"]  # checker-driven rework in trace
        assert step["seqs"], step
    # the rework is visible in the trace entries too
    assert any(
        t.get("state") == "STEP_REWORK_QUEUED"
        for step in out["steps"] for t in step["trace"]
    )


def test_archetype_stats_local_fallback_names_missing_surface(state_dir):
    gsd.run_profile(
        BLOCKING_PLAN, _executor_ok, lambda u, e, a: "PASS", state_dir=str(state_dir)
    )
    stats = gsd.archetype_stats(state_dir=str(state_dir))
    assert stats["source"] == "local-fallback"
    assert stats["missing_surface"], stats
    assert "substrate" in stats["missing_surface"].lower()
    assert stats["local_durations_n"] > 0, stats
    assert stats["stats"], "local histories must produce distributions"
