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
    for i, verdict in enumerate(PhaseVerdict):
        phase_id = str(i + 1)
        got = store.apply_verdict(phase_id, verdict, correlation_id=f"c-{verdict.value}",
                                  **_kwargs(verdict))
        assert got["stage"] == VERDICT_TO_PHASE_STATE[verdict]
        assert got["verdict"] == verdict.value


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
    # state-based idempotence: a redelivery under a new correlation also no-ops
    redelivered = store.apply_verdict("9", "passed", correlation_id="c-other")
    assert redelivered == first
    # and via the routed transition_phase path
    assert store.transition_phase("9", "passed", correlation_id="c1") == first
    assert store.get_phase_state("9")["correlation_id"] == "c1"
