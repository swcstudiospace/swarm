"""U30: Core PhaseVerdict -> phase-state mapping; single verdict writer; idempotent apply."""
import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.phase_state_store import (
    VERDICT_TO_PHASE_STATE,
    PhaseStateStore,
    phase_state_for_verdict,
)
from swarm.scheduler_ports import PhaseVerdict

DIGEST = "a" * 64
DEBT = [{"item": "x", "owner": "a", "accepted_by": "user", "accepted_at": "2026-01-01T00:00:00Z"}]
AWAITING = {"kind": "user_ruling", "detail": "pick one"}


@pytest.fixture(autouse=True)
def _owner_authority(monkeypatch):
    # F-62: passed verdicts require owner mint authority (or a signed
    # evidence envelope); these tests exercise the owner path.
    _key = "test-owner-signing-key-0123456789abcdef"
    monkeypatch.setenv("SWARM_SIGNING_KEY", _key)
    monkeypatch.setenv("SWARM_ATTESTATION_MINT_TOKEN", _key)


@pytest.fixture
def store(tmp_path):
    return PhaseStateStore(tmp_path / "tasks.db")


def _kwargs(verdict: PhaseVerdict) -> dict:
    if verdict is PhaseVerdict.PASSED:
        return {"evidence_digest": DIGEST}
    if verdict is PhaseVerdict.PASSED_WITH_DEBT:
        return {"evidence_digest": DIGEST, "debt": DEBT}
    if verdict is PhaseVerdict.HUMAN_NEEDED:
        return {"awaiting": AWAITING}
    return {}


def test_mapping_table_total_over_phase_verdict_enum():
    assert set(VERDICT_TO_PHASE_STATE) == set(PhaseVerdict)
    for verdict in PhaseVerdict:
        assert phase_state_for_verdict(verdict) == VERDICT_TO_PHASE_STATE[verdict]
        assert phase_state_for_verdict(verdict.value) == VERDICT_TO_PHASE_STATE[verdict]


def test_unknown_verdict_is_loud(store):
    with pytest.raises(SwarmError) as ei:
        phase_state_for_verdict("shipped-it")
    assert ei.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", "shipped-it", correlation_id="c1")
    assert ei.value.code is ErrorCode.E_INPUT


def test_apply_each_verdict_fresh_phase_lands_on_mapped_state(store):
    # F4: a fresh phase's predecessor is the undiscussed default, so only
    # verdicts with a legal edge from there land directly; the rest are
    # refused until a legal predecessor stage is established.
    for i, verdict in enumerate([PhaseVerdict.GAPS_FOUND, PhaseVerdict.HUMAN_NEEDED]):
        phase_id = str(i + 1)
        got = store.apply_verdict(phase_id, verdict, correlation_id=f"c-{verdict.value}",
                                  **_kwargs(verdict))
        assert got["stage"] == VERDICT_TO_PHASE_STATE[verdict]
        assert got["verdict"] == verdict.value
    for verdict in [PhaseVerdict.PASSED, PhaseVerdict.PASSED_WITH_DEBT,
                    PhaseVerdict.FAILED, PhaseVerdict.UNVERIFIED, PhaseVerdict.NOT_RUN]:
        with pytest.raises(SwarmError) as ei:
            store.apply_verdict("7", verdict, correlation_id=f"c-{verdict.value}",
                                **_kwargs(verdict))
        assert ei.value.code is ErrorCode.E_CONTRACT
        assert store.get_phase_state("7")["verdict"] == "not_run"


@pytest.mark.parametrize("verdict", [PhaseVerdict.PASSED, PhaseVerdict.PASSED_WITH_DEBT,
                                     PhaseVerdict.GAPS_FOUND, PhaseVerdict.HUMAN_NEEDED])
def test_apply_each_live_verdict_from_verification(store, verdict):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    got = store.apply_verdict("9", verdict, correlation_id="c1", **_kwargs(verdict))
    assert got["stage"] == VERDICT_TO_PHASE_STATE[verdict]
    assert got["verdict"] == verdict.value


def test_apply_verdict_illegal_from_live_row_is_e_contract(store):
    store.put_phase_state({"phase_id": "9", "stage": "executing", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                            evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT
    # failed has no §4.3 entry edge from a live row: loud, not silent.
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", PhaseVerdict.FAILED, correlation_id="c1")
    assert ei.value.code is ErrorCode.E_CONTRACT


def test_apply_verdict_owner_fallback_refuses_public_dev_key(store, monkeypatch):
    # F-74: setting token == signing key to the public dev key must not
    # self-attest a passed verdict (real_key_configured required).
    monkeypatch.setenv("SWARM_SIGNING_KEY", "dev-insecure-key")
    monkeypatch.setenv("SWARM_ATTESTATION_MINT_TOKEN", "dev-insecure-key")
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                            evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_POLICY


def test_apply_verdict_guards_preserved(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:  # passed without digest
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1")
    assert ei.value.code is ErrorCode.E_CONTRACT


def test_single_writer_put_cannot_change_verdict_of_existing_row(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "gaps_found", "verdict": "gaps_found",
                               "correlation_id": "foreign"})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "verdict"
    # same-verdict raw writes (seeding/non-verdict updates) stay allowed
    got = store.put_phase_state({"phase_id": "9", "stage": "verification",
                                 "verdict": "unverified", "correlation_id": "seed2",
                                 "evidence": {"units": {"T-1": "DONE"}}})
    assert got["evidence"]["units"] == {"T-1": "DONE"}


def test_transition_phase_verdict_target_routes_through_owner(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    got = store.transition_phase("9", "passed", correlation_id="c1", evidence_digest=DIGEST)
    assert got["verdict"] == "passed" and got["stage"] == "passed"
    # illegal paths keep their old typed refusal (executing -> passed)
    store.put_phase_state({"phase_id": "10", "stage": "executing", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.transition_phase("10", "passed", correlation_id="c1", evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT


def test_duplicate_application_is_noop_winner_return(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    first = store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                                evidence_digest=DIGEST)
    again = store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                                evidence_digest=DIGEST)
    assert again == first  # same updated_at/correlation: one transition only
    # F5: a redelivery under a foreign correlation is not the same
    # delivery — it is refused, not silently treated as a winner return.
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", "passed", correlation_id="c-other",
                            evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT
    # and via the routed transition_phase path
    assert store.transition_phase("9", "passed", correlation_id="c1",
                                  evidence_digest=DIGEST) == first
    assert store.get_phase_state("9")["correlation_id"] == "c1"


def test_redelivery_missing_or_mismatched_payload_is_e_contract(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1", evidence_digest=DIGEST)
    # Same correlation_id="c1" below: each case isolates its own payload
    # clause instead of failing earlier on correlation mismatch.
    with pytest.raises(SwarmError) as ei:  # passed redelivery without digest
        store.apply_verdict("9", "passed", correlation_id="c1")
    assert ei.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as ei:  # mismatched digest
        store.apply_verdict("9", "passed", correlation_id="c1", evidence_digest="b" * 64)
    assert ei.value.code is ErrorCode.E_CONTRACT
    store.put_phase_state({"phase_id": "10", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("10", PhaseVerdict.PASSED_WITH_DEBT, correlation_id="c1",
                        evidence_digest=DIGEST, debt=DEBT)
    with pytest.raises(SwarmError) as ei:  # different debt on redelivery
        store.apply_verdict("10", PhaseVerdict.PASSED_WITH_DEBT.value, correlation_id="c1",
                            evidence_digest=DIGEST,
                            debt=[{"item": "y", "owner": "a", "accepted_by": "user",
                                   "accepted_at": "2026-01-01T00:00:00Z"}])
    assert ei.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as ei:  # debt omitted on redelivery
        store.apply_verdict("10", PhaseVerdict.PASSED_WITH_DEBT.value, correlation_id="c1",
                            evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT
    store.apply_verdict("11", PhaseVerdict.HUMAN_NEEDED, correlation_id="c1", awaiting=AWAITING)
    with pytest.raises(SwarmError) as ei:  # changed awaiting on redelivery
        store.apply_verdict("11", "human_needed", correlation_id="c1",
                            awaiting={"kind": "ci_evidence", "detail": "logs"})
    assert ei.value.code is ErrorCode.E_CONTRACT


@pytest.mark.parametrize("unset", ["SWARM_ATTESTATION_MINT_TOKEN", "SWARM_SIGNING_KEY"])
@pytest.mark.parametrize("verdict", [PhaseVerdict.PASSED, PhaseVerdict.PASSED_WITH_DEBT])
def test_a_passed_verdict_needs_owner_authority_and_a_real_key(store, monkeypatch, verdict, unset):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    monkeypatch.delenv(unset)
    if unset == "SWARM_SIGNING_KEY":  # the public dev key never attests a passed verdict, whatever the mint token says
        monkeypatch.setenv("SWARM_ALLOW_INSECURE_DEV_KEY", "1")
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", verdict, correlation_id="c1", **_kwargs(verdict))
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["verdict"] == "unverified"


def test_forged_verdict_owner_bool_is_refused(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "passed", "verdict": "passed",
                               "correlation_id": "x", "evidence": {"verifier_digest": DIGEST}},
                              _verdict_owner=True)
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["verdict"] == "unverified"


def test_raw_put_cannot_move_stage_to_verdict_state_or_arbitrarily(store):
    store.put_phase_state({"phase_id": "9", "stage": "executing", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:  # stage='passed' keeping old verdict
        store.put_phase_state({"phase_id": "9", "stage": "passed", "verdict": "unverified",
                               "correlation_id": "x", "evidence": {"verifier_digest": DIGEST}})
    assert ei.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as ei:  # arbitrary stage move, no legal edge
        store.put_phase_state({"phase_id": "9", "stage": "planned", "verdict": "unverified",
                               "correlation_id": "x"})
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["stage"] == "executing"


def test_fields_cannot_override_owned_keys(store):
    with pytest.raises(SwarmError) as ei:  # evidence smuggled via fields
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                            evidence={"verifier_digest": DIGEST})
    assert ei.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as ei:  # verdict override via fields
        store.apply_verdict("9", PhaseVerdict.FAILED, correlation_id="c1", verdict="passed")
    assert ei.value.code is ErrorCode.E_INPUT
    assert store.get_phase_state("9")["verdict"] == "not_run"


def test_fresh_transition_phase_establishes_directly(store):
    # F4: fresh transitions take legal edges from the undiscussed
    # default only — passed/failed have none, gaps_found/human_needed do.
    with pytest.raises(SwarmError) as ei:
        store.transition_phase("7", "passed", correlation_id="c1", evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as ei:
        store.transition_phase("8", "failed", correlation_id="c1")
    assert ei.value.code is ErrorCode.E_CONTRACT
    got = store.transition_phase("7", "gaps_found", correlation_id="c1")
    assert got["verdict"] == "gaps_found" and got["stage"] == "gaps_found"
    got = store.transition_phase("8", "human_needed", correlation_id="c1", awaiting=AWAITING)
    assert got["verdict"] == "human_needed" and got["stage"] == "human_needed"


def test_failed_emit_stays_pending_and_redelivery_reemits(store, monkeypatch):
    from swarm import loop_contract

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    real_emit = loop_contract.emit_transition
    calls = []

    def flaky(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError("sink down")
        return real_emit(**kw)

    monkeypatch.setattr(loop_contract, "emit_transition", flaky)
    with pytest.raises(RuntimeError):
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                            evidence_digest=DIGEST)
    assert store.get_phase_state("9")["verdict"] == "passed"  # row written, event pending
    got = store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                              evidence_digest=DIGEST)
    assert got["verdict"] == "passed"
    assert len(calls) == 2  # pending event re-emitted on redelivery
    store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                        evidence_digest=DIGEST)
    assert len(calls) == 2  # cleared: no duplicate emit


def test_concurrent_apply_verdict_exactly_one_wins(store):
    import threading

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    barrier = threading.Barrier(2)
    outcomes = []

    def run(digest):
        barrier.wait(timeout=10)
        try:
            outcomes.append(("ok", store.apply_verdict(
                "9", PhaseVerdict.PASSED, correlation_id=f"c-{digest[:1]}",
                evidence_digest=digest)["verdict"]))
        except SwarmError as exc:
            outcomes.append(("err", exc.code))

    threads = [threading.Thread(target=run, args=(d,)) for d in ("a" * 64, "b" * 64)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(k for k, _ in outcomes) == ["err", "ok"]


def test_raw_put_preserves_pending_and_cannot_rewrite_guard_evidence(store, monkeypatch):
    from swarm import loop_contract

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    real_emit = loop_contract.emit_transition
    calls = []

    def flaky(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError("sink down")
        return real_emit(**kw)

    monkeypatch.setattr(loop_contract, "emit_transition", flaky)
    with pytest.raises(RuntimeError):
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                            evidence_digest=DIGEST)
    # F3: same stage/verdict raw put cannot rewrite the guard digest.
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "passed", "verdict": "passed",
                               "correlation_id": "foreign",
                               "evidence": {"verifier_digest": "b" * 64}})
    assert ei.value.code is ErrorCode.E_POLICY
    # F1: a same-verdict raw put that keeps the guard evidence preserves
    # the unflushed outbox event instead of erasing it.
    store.put_phase_state({"phase_id": "9", "stage": "passed", "verdict": "passed",
                           "correlation_id": "c1",
                           "evidence": {"verifier_digest": DIGEST}})
    got = store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                              evidence_digest=DIGEST)
    assert got["verdict"] == "passed"
    assert len(calls) == 2  # pending event survived the raw put and re-emitted


def test_concurrent_flush_emits_pending_exactly_once(store, monkeypatch):
    import threading
    import time

    from swarm import loop_contract

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    real_emit = loop_contract.emit_transition
    state = {"seen": 0, "ok": 0}

    def slow(**kw):
        state["seen"] += 1
        if state["seen"] == 1:
            raise RuntimeError("sink down")
        time.sleep(0.3)  # widen the read-emit-clear race window (F2)
        ev = real_emit(**kw)
        state["ok"] += 1
        return ev

    monkeypatch.setattr(loop_contract, "emit_transition", slow)
    with pytest.raises(RuntimeError):
        store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                            evidence_digest=DIGEST)
    barrier = threading.Barrier(2)
    errors = []

    def run():
        barrier.wait(timeout=10)
        try:
            store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                                evidence_digest=DIGEST)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert state["ok"] == 1  # exactly one emission despite the race


def test_fresh_raw_put_cannot_manufacture_verdict_row(store):
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "passed", "verdict": "passed",
                               "correlation_id": "x",
                               "evidence": {"verifier_digest": DIGEST}})
    assert ei.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "passed",
                               "correlation_id": "x",
                               "evidence": {"verifier_digest": DIGEST}})
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["verdict"] == "not_run"


def test_f53_fresh_raw_put_verdict_spelled_stages_canonicalise_mapped(store):
    # F53: 'unverified'/'not_run' as a fresh stage spelling must seat
    # the row at its mapped stage (verification/undiscussed), never at
    # the illegal stage='unverified'/'not_run' itself.
    got = store.put_phase_state({"phase_id": "9", "stage": "unverified",
                                 "verdict": "unverified", "correlation_id": "seed"})
    assert got["stage"] == "verification" and got["verdict"] == "unverified"
    # The seeded row can proceed through the legal-edge verdict writer.
    got = store.apply_verdict("9", PhaseVerdict.GAPS_FOUND, correlation_id="c1")
    assert got["stage"] == "gaps_found"
    got = store.put_phase_state({"phase_id": "10", "stage": "not_run",
                                 "verdict": "not_run", "correlation_id": "seed"})
    assert got["stage"] == "undiscussed" and got["verdict"] == "not_run"


def test_redelivery_hold_exit_ruling_and_strict_evidence(store):
    # Verdict reached by leaving blocked_hold: the ruling is recorded in
    # evidence and must be re-supplied (and match) on redelivery (F5).
    # F33: hold rows are seeded via transition_phase, not raw put.
    store.transition_phase("9", "blocked_hold", correlation_id="seed",
                           holds=[{"kind": "blocked_hold", "reason": "B2"}])
    store.transition_phase("9", "verification", correlation_id="c1", ruling_ref="ruling-1")
    # F34: the hold-exit ruling is NOT inherited into the PASSED verdict;
    # it must be re-supplied on apply_verdict to bind to this verdict.
    got = store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                              evidence_digest=DIGEST)
    assert "ruling_ref" not in got["evidence"]
    got = store.apply_verdict("9", "passed", correlation_id="c1", evidence_digest=DIGEST)
    assert got["verdict"] == "passed"
    with pytest.raises(SwarmError) as ei:  # a ruling the verdict never recorded
        store.apply_verdict("9", "passed", correlation_id="c1", evidence_digest=DIGEST,
                            ruling_ref="ruling-1")
    assert ei.value.code is ErrorCode.E_CONTRACT
    # F6: a row whose stored evidence lacks a digest matches no digest.
    store.put_phase_state({"phase_id": "10", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("10", PhaseVerdict.GAPS_FOUND, correlation_id="c1")
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("10", "gaps_found", correlation_id="c1",
                            evidence_digest="b" * 64)
    assert ei.value.code is ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("10", "gaps_found", correlation_id="c1",
                            ruling_ref="invented-ruling")
    assert ei.value.code is ErrorCode.E_CONTRACT


def test_transition_passed_with_recorded_debt_routes_through_verdict_writer(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:  # no debt -> verdict guard, no bogus stage row
        store.transition_phase("9", "passed_with_recorded_debt", correlation_id="c1",
                               evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT
    assert store.get_phase_state("9")["verdict"] == "unverified"
    got = store.transition_phase("9", "passed_with_recorded_debt", correlation_id="c1",
                                 evidence_digest=DIGEST, debt=DEBT)
    assert got["verdict"] == PhaseVerdict.PASSED_WITH_DEBT.value
    assert got["stage"] == "passed_with_recorded_debt"


def test_fresh_gaps_verdict_and_passed_row_provenance_fence(store):
    with pytest.raises(SwarmError) as ei:  # fresh gaps_found verdict via stage=verification
        store.put_phase_state({"phase_id": "9", "stage": "verification",
                               "verdict": "gaps_found", "correlation_id": "x"})
    assert ei.value.code is ErrorCode.E_POLICY
    store.put_phase_state({"phase_id": "10", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("10", PhaseVerdict.PASSED, correlation_id="c1", evidence_digest=DIGEST)
    for bad in ({"correlation_id": "foreign"},
                {"holds": [{"kind": "blocked_hold"}]},
                {"evidence": {"verifier_digest": DIGEST, "extra": 1}}):
        state = {"phase_id": "10", "stage": "passed", "verdict": "passed",
                 "correlation_id": "c1", "evidence": {"verifier_digest": DIGEST}}
        state.update(bad)
        with pytest.raises(SwarmError) as ei:
            store.put_phase_state(state)
        assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("10")["correlation_id"] == "c1"


def test_raw_put_cannot_exit_hold_without_ruling_or_run_while_held(store):
    # F33: seeded via the audited transition writer (verdict stays
    # not_run), never by raw put carrying a REST verdict.
    store.transition_phase("9", "blocked_hold", correlation_id="seed",
                           holds=[{"kind": "blocked_hold", "reason": "B2"}])
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "not_run",
                               "correlation_id": "c1"})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "ruling_ref"
    assert store.get_phase_state("9")["stage"] == "blocked_hold"
    # F29: an invented ruling does not make a raw hold-exit legal either.
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "not_run",
                               "correlation_id": "c1", "evidence": {"ruling_ref": "invented"}})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "ruling_ref"
    assert store.get_phase_state("9")["stage"] == "blocked_hold"
    # Legitimate exit goes through the owner writer (audited emit).
    store.transition_phase("9", "verification", correlation_id="c1", ruling_ref="ruling-1")
    assert store.get_phase_state("9")["evidence"]["ruling_ref"] == "ruling-1"
    # F30: the stored ruling on this pre-verdict row cannot be erased
    # by a same-stage or stage-change put.
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "not_run",
                               "correlation_id": "c1", "evidence": {},
                               "holds": [{"kind": "blocked_hold", "reason": "B2"}]})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "ruling_ref"
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "executing", "verdict": "not_run",
                               "correlation_id": "c1", "evidence": {},
                               "holds": [{"kind": "blocked_hold", "reason": "B2"}]})
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["evidence"]["ruling_ref"] == "ruling-1"
    # F48: holds are seeded via transition_phase, not a fresh raw put.
    store.transition_phase("10", "blocked_hold", correlation_id="seed",
                           holds=[{"kind": "held", "reason": "wait"}])
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "10", "stage": "executing", "verdict": "not_run",
                               "correlation_id": "c1",
                               "holds": [{"kind": "held", "reason": "wait"}]})
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("10")["stage"] == "blocked_hold"


def test_fresh_alias_stage_and_digest_plant_and_same_stage_hold_removal_fenced(store):
    # F10: alias verdict-as-state stage cannot seed a fresh row either.
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "8", "stage": "passed_with_debt",
                               "verdict": "unverified", "correlation_id": "x"})
    assert ei.value.code is ErrorCode.E_POLICY
    # F7: a digest cannot be planted on a pre-verdict row by raw put.
    store.put_phase_state({"phase_id": "9", "stage": "executing", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "executing", "verdict": "unverified",
                               "correlation_id": "seed2",
                               "evidence": {"verifier_digest": "a" * 64}})
    assert ei.value.code is ErrorCode.E_POLICY
    # F11: holds cannot be dropped by a same-stage raw put on a hold row.
    store.transition_phase("10", "blocked_hold", correlation_id="seed",
                           holds=[{"kind": "blocked_hold", "reason": "B2"}])
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "10", "stage": "blocked_hold",
                               "verdict": "not_run", "correlation_id": "seed2", "holds": []})
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("10")["holds"] == [{"kind": "blocked_hold", "reason": "B2"}]
    # F8: alias verdict spelling is not a verdict change on a seated row.
    store.put_phase_state({"phase_id": "11", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("11", PhaseVerdict.PASSED_WITH_DEBT, correlation_id="c1",
                        evidence_digest=DIGEST, debt=DEBT)
    got = store.put_phase_state({"phase_id": "11", "stage": "passed_with_recorded_debt",
                                 "verdict": "passed_with_debt", "correlation_id": "c1",
                                 "evidence": {"verifier_digest": DIGEST}, "debt": DEBT})
    # F16: canonicalised on write, so the row seats canonically and a
    # redelivery under the canonical verdict is recognised (not E-CONTRACT).
    assert got["verdict"] == "passed_with_recorded_debt"
    assert got["stage"] == "passed_with_recorded_debt"
    again = store.apply_verdict("11", PhaseVerdict.PASSED_WITH_DEBT, correlation_id="c1",
                                evidence_digest=DIGEST, debt=DEBT)
    assert again["verdict"] == "passed_with_recorded_debt"


def test_f56_transition_to_executing_rejects_caller_supplied_held_hold(store):
    store.put_phase_state({"phase_id": "9", "stage": "planned", "verdict": "not_run",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.transition_phase("9", "executing", correlation_id="c1",
                               holds=[{"kind": "held"}])
    assert ei.value.code is ErrorCode.E_CONTRACT
    assert ei.value.details.get("field") == "holds"
    assert store.get_phase_state("9")["stage"] == "planned"


def test_f57_same_stage_put_fence_tolerates_none_state(store):
    existing = {"stage": "undiscussed", "verdict": "not_run", "evidence": {},
                "holds": [], "awaiting": None, "debt": [], "correlation_id": "c1"}
    PhaseStateStore._check_put_fence(existing, "undiscussed", "not_run")


def test_new_transition_preserves_unflushed_pending_event(store, monkeypatch):
    from swarm import loop_contract

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    real_emit = loop_contract.emit_transition
    emitted, calls = [], 0

    def flaky(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("sink down")
        ev = real_emit(**kw)
        emitted.append(kw)
        return ev

    monkeypatch.setattr(loop_contract, "emit_transition", flaky)
    with pytest.raises(RuntimeError):
        store.apply_verdict("9", PhaseVerdict.GAPS_FOUND, correlation_id="c1")
    store.transition_phase("9", "verification", correlation_id="c2")
    assert [e["to"] for e in emitted] == ["gaps_found", "verification"]


def test_flush_lock_entry_is_evicted(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("9", PhaseVerdict.GAPS_FOUND, correlation_id="c1")
    key = (str(store.path.resolve()), "9")
    assert key not in PhaseStateStore._flush_locks
    assert key not in PhaseStateStore._flush_lock_refs


def test_transition_nonverdict_path_cannot_plant_digest_and_unverified_parks_mapped(store):
    # F14: evidence_digest on a non-verdict transition is refused and an
    # inherited digest is stripped, so it cannot reach a later verdict.
    store.put_phase_state({"phase_id": "9", "stage": "executing", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.transition_phase("9", "verification", correlation_id="c1",
                               evidence_digest=DIGEST)
    assert ei.value.code is ErrorCode.E_CONTRACT
    assert "verifier_digest" not in store.get_phase_state("9")["evidence"]
    # F17: 'unverified' parks at its mapped stage via the verdict writer,
    # never seated as stage='unverified'.
    got = store.transition_phase("9", "unverified", correlation_id="c1")
    assert got["stage"] == "verification" and got["verdict"] == "unverified"


def test_flush_duplicate_pending_payloads_removed_positionally(store, monkeypatch):
    # F15: identical queued payloads are each emitted once per queue
    # entry and the queue is cleared positionally, not by value.
    from swarm import loop_contract
    from swarm.state_store import _tx

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    payload = store._pending_payload("9", "verification", "gaps_found", "c1", [])
    queued = store._merge_pending(store._merge_pending(payload, payload), payload)
    conn = store._conn()
    try:
        with _tx(conn):
            conn.execute("UPDATE phase_state SET pending_emit_json=? WHERE phase_id=?",
                         (queued, "9"))
    finally:
        conn.close()
    emitted = []

    def ok(**kw):
        emitted.append(kw)
        return {"ok": True}

    monkeypatch.setattr(loop_contract, "emit_transition", ok)
    store._flush_pending("9")
    assert len(emitted) == 3
    assert store._flush_pending("9") is None
    assert len(emitted) == 3


def _seat_legacy_alias_row(store, phase_id="9"):
    from swarm.state_store import _tx

    conn = store._conn()
    try:
        with _tx(conn):
            conn.execute("UPDATE phase_state SET stage='passed_with_debt', "
                         "verdict='passed_with_debt' WHERE phase_id=?", (phase_id,))
    finally:
        conn.close()


def test_f22_legacy_alias_row_same_stage_put_cannot_forge_provenance(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("9", PhaseVerdict.PASSED_WITH_DEBT, correlation_id="c1",
                        evidence_digest=DIGEST, debt=DEBT)
    _seat_legacy_alias_row(store)
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "passed_with_debt",
                               "verdict": "passed_with_debt", "correlation_id": "foreign",
                               "evidence": {"verifier_digest": DIGEST}, "debt": DEBT})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "correlation_id"
    assert store.get_phase_state("9")["correlation_id"] == "c1"


def test_f23_raw_put_cannot_plant_ruling_ref_on_preverdict_row(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "verification",
                               "verdict": "unverified", "correlation_id": "seed",
                               "evidence": {"ruling_ref": "invented-ruling"}})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "ruling_ref"
    with pytest.raises(SwarmError) as ei:  # fresh row likewise
        store.put_phase_state({"phase_id": "10", "stage": "verification",
                               "verdict": "unverified", "correlation_id": "seed",
                               "evidence": {"ruling_ref": "invented-ruling"}})
    assert ei.value.code is ErrorCode.E_POLICY


def test_f24_same_stage_put_cannot_rewrite_hold_correlation_or_evidence(store):
    store.transition_phase("9", "blocked_hold", correlation_id="seed",
                           holds=[{"kind": "blocked_hold", "reason": "B2"}])
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "blocked_hold",
                               "verdict": "not_run", "correlation_id": "foreign",
                               "holds": [{"kind": "blocked_hold", "reason": "B2"}]})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "correlation_id"
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "blocked_hold",
                               "verdict": "not_run", "correlation_id": "seed",
                               "holds": [{"kind": "blocked_hold", "reason": "B2"}],
                               "evidence": {"units": {"T-1": "DONE"}}})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "evidence"
    assert store.get_phase_state("9")["correlation_id"] == "seed"


def test_f25_transition_own_path_canonicalizes_legacy_alias_stage(store):
    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    store.apply_verdict("9", PhaseVerdict.PASSED_WITH_DEBT, correlation_id="c1",
                        evidence_digest=DIGEST, debt=DEBT)
    _seat_legacy_alias_row(store)
    with pytest.raises(SwarmError) as ei:
        store.transition_phase("9", "verification", correlation_id="c1")
    assert ei.value.code is ErrorCode.E_CONTRACT
    assert "passed_with_recorded_debt -> verification" in str(ei.value)


def test_f33_fresh_raw_put_cannot_seed_hold_with_rest_verdict(store):
    for stage in ("blocked_hold", "conflict_hold"):
        with pytest.raises(SwarmError) as ei:
            store.put_phase_state({"phase_id": "9", "stage": stage,
                                   "verdict": "gaps_found", "correlation_id": "attacker",
                                   "holds": [{"kind": "blocked_hold", "reason": "x"}]})
        assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["verdict"] == "not_run"


def test_f37_nonhold_transition_cannot_plant_or_inherit_ruling(store):
    store.transition_phase("9", "blocked_hold", correlation_id="seed",
                           holds=[{"kind": "blocked_hold", "reason": "B2"}])
    store.transition_phase("9", "verification", correlation_id="c1", ruling_ref="ruling-1")
    assert store.get_phase_state("9")["evidence"]["ruling_ref"] == "ruling-1"
    with pytest.raises(SwarmError) as ei:  # ruling on a non-hold exit
        store.transition_phase("9", "blocked_hold", correlation_id="c2",
                               ruling_ref="invented")
    assert ei.value.code is ErrorCode.E_CONTRACT
    # inherited ruling is stripped on the next non-verdict transition
    got = store.transition_phase("9", "blocked_hold", correlation_id="c2")
    assert "ruling_ref" not in got["evidence"]


def test_f35_same_stage_put_cannot_deduplicate_stored_holds(store):
    hold = {"kind": "blocked_hold", "reason": "B2"}
    store.transition_phase("9", "blocked_hold", correlation_id="seed",
                           holds=[hold, dict(hold)])
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "blocked_hold",
                               "verdict": "not_run", "correlation_id": "seed",
                               "holds": [hold]})
    assert ei.value.code is ErrorCode.E_POLICY
    assert store.get_phase_state("9")["holds"] == [hold, hold]


def test_f44_f45_planted_payload_not_inherited_into_passed(store):
    # F48 coverage: forged debt/awaiting/holds on a fresh row is refused.
    for payload in ({"debt": DEBT}, {"awaiting": AWAITING},
                    {"holds": [{"kind": "held", "reason": "forged"}]}):
        state = {"phase_id": "9", "stage": "verification",
                 "verdict": "unverified", "correlation_id": "seed"}
        state.update(payload)
        with pytest.raises(SwarmError) as ei:
            store.put_phase_state(state)
        assert ei.value.code is ErrorCode.E_POLICY
    store.put_phase_state({"phase_id": "9", "stage": "verification",
                           "verdict": "unverified", "correlation_id": "seed"})
    # F48: same-stage and stage-change raw puts cannot plant/change
    # debt/awaiting/holds on the pre-verdict row either.
    for payload in ({"debt": DEBT}, {"awaiting": AWAITING},
                    {"holds": [{"kind": "held", "reason": "forged"}]}):
        state = {"phase_id": "9", "stage": "verification",
                 "verdict": "unverified", "correlation_id": "seed"}
        state.update(payload)
        with pytest.raises(SwarmError) as ei:
            store.put_phase_state(state)
        assert ei.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "executing",
                               "verdict": "unverified", "correlation_id": "seed",
                               "debt": DEBT})
    assert ei.value.code is ErrorCode.E_POLICY
    # Unit-state evidence may be updated pre-verdict, but it is never
    # inherited into the verdict row.
    store.put_phase_state({"phase_id": "9", "stage": "verification",
                           "verdict": "unverified", "correlation_id": "seed",
                           "evidence": {"units": {"T-1": "DONE"}}})
    got = store.apply_verdict("9", PhaseVerdict.PASSED, correlation_id="c1",
                              evidence_digest=DIGEST)
    assert got["debt"] == [] and got["awaiting"] is None and got["holds"] == []
    assert got["evidence"] == {"verifier_digest": DIGEST}
    again = store.apply_verdict("9", "passed", correlation_id="c1",
                                evidence_digest=DIGEST)
    assert again == got
    with pytest.raises(SwarmError) as ei:
        store.apply_verdict("9", "passed", correlation_id="c1",
                            evidence_digest=DIGEST, debt=DEBT)
    assert ei.value.code is ErrorCode.E_CONTRACT


def test_f63_raw_put_rest_verdict_over_unresolvable_stored_verdict_refused(store):
    from swarm.state_store import _tx

    store.put_phase_state({"phase_id": "9", "stage": "verification", "verdict": "unverified",
                           "correlation_id": "seed"})
    conn = store._conn()
    try:
        with _tx(conn):
            conn.execute("UPDATE phase_state SET verdict='legacy-garbage' WHERE phase_id='9'")
    finally:
        conn.close()
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "verification",
                               "verdict": "passed", "correlation_id": "seed",
                               "evidence": {"verifier_digest": DIGEST}})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "verdict"
    assert store.get_phase_state("9")["verdict"] == "legacy-garbage"
    got = store.put_phase_state({"phase_id": "9", "stage": "verification",
                                 "verdict": "not_run", "correlation_id": "seed"})
    assert got["verdict"] == "not_run"


def test_f64_flush_pending_lock_failure_not_masked_by_nameerror(store, monkeypatch):
    class _ExplodingLocks(dict):
        def setdefault(self, *args, **kwargs):
            raise RuntimeError("setdefault boom")

    monkeypatch.setattr(PhaseStateStore, "_flush_locks", _ExplodingLocks())
    with pytest.raises(RuntimeError, match="setdefault boom"):
        store._flush_pending("9")


def test_f2_same_stage_put_canonicalises_preverdict_stage_spellings(store):
    # F2: 'unverified' on an existing verification row (and 'not_run' on
    # an undiscussed row) is a same-stage put, not a stage move.
    store.put_phase_state({"phase_id": "9", "stage": "verification",
                           "verdict": "unverified", "correlation_id": "seed"})
    got = store.put_phase_state({"phase_id": "9", "stage": "unverified",
                                 "verdict": "unverified", "correlation_id": "seed2",
                                 "evidence": {"units": {"T-1": "DONE"}}})
    assert got["stage"] == "verification" and got["verdict"] == "unverified"
    store.put_phase_state({"phase_id": "10", "stage": "undiscussed",
                           "verdict": "not_run", "correlation_id": "seed"})
    got = store.put_phase_state({"phase_id": "10", "stage": "not_run",
                                 "verdict": "not_run", "correlation_id": "seed2",
                                 "evidence": {"units": {"T-1": "DONE"}}})
    assert got["stage"] == "undiscussed" and got["verdict"] == "not_run"
    # Inverse: a canonical spelling on a legacy-seated row is same-stage.
    from swarm.state_store import _tx

    conn = store._conn()
    try:
        with _tx(conn):
            conn.execute("UPDATE phase_state SET stage='unverified' WHERE phase_id='9'")
    finally:
        conn.close()
    got = store.put_phase_state({"phase_id": "9", "stage": "verification",
                                 "verdict": "unverified", "correlation_id": "seed3"})
    assert got["stage"] == "verification"


def test_f3_fresh_raw_put_unknown_stage_refused(store):
    # F3: an unknown stage would seat a row no legal edge can leave.
    with pytest.raises(SwarmError) as ei:
        store.put_phase_state({"phase_id": "9", "stage": "not_a_stage",
                               "verdict": "not_run", "correlation_id": "seed"})
    assert ei.value.code is ErrorCode.E_POLICY
    assert ei.value.details.get("field") == "stage"
    assert store.get_phase_state("9")["stage"] == "undiscussed"
    assert store.get_phase_state("9")["verdict"] == "not_run"
