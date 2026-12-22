"""U40: signed pause/stop/circuit-reset entries — sign/verify/refuse (ephemeral keys only)."""
from __future__ import annotations

import pytest

from swarm.control_mutation_guard import (
    CONTROL_MUTATION_ACTIONS,
    CONTROL_MUTATION_KEY_ENV,
    ControlMutationGuardError,
    anchor_signed_control_mutation,
    control_mutation_key_id,
    make_signed_control_mutation,
    require_signed_control_mutation,
    sign_control_mutation,
    verify_control_mutation,
)
from swarm.errors import ErrorCode

# Ephemeral per-test keys: never production values.
_KEY = b"u40-ephemeral-key-0123456789ab"
_OTHER_KEY = b"u40-other-ephemeral-key-98765"


def _entry(action: str = "pause", target: str = "p1") -> dict:
    return {
        "action": action,
        "target": target,
        "approver": "operator-1",
        "issued_at": "2026-12-22T00:00:00Z",
    }


def test_signed_mutation_accepted_and_bound():
    signed = sign_control_mutation(_entry(), key=_KEY)
    assert signed["key_id"] == control_mutation_key_id(_KEY)
    assert verify_control_mutation(signed, key=_KEY)
    out = require_signed_control_mutation(
        signed, key=_KEY, expected_action="pause", expected_target="p1")
    assert out["approver"] == "operator-1"
    assert CONTROL_MUTATION_ACTIONS == {"pause", "stop", "circuit-reset"}


def test_signing_does_not_mutate_input_and_strips_old_sig():
    entry = _entry()
    signed = sign_control_mutation({**entry, "sig": "stale"}, key=_KEY)
    assert "sig" not in entry and "key_id" not in entry
    assert signed["sig"] != "stale"


@pytest.mark.parametrize("field,replacement", [
    ("action", "stop"),
    ("target", "other-project"),
    ("approver", "attacker"),
    ("issued_at", "2026-12-22T01:00:00Z"),
])
def test_tampered_field_refused_typed(field, replacement):
    signed = sign_control_mutation(_entry(), key=_KEY)
    signed[field] = replacement
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation(signed, key=_KEY)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert excinfo.value.reason == "tampered"


def test_unsigned_refused_typed():
    for entry in (_entry(), {**_entry(), "sig": ""}, None):
        with pytest.raises(ControlMutationGuardError) as excinfo:
            require_signed_control_mutation(entry, key=_KEY)  # type: ignore[arg-type]
        assert excinfo.value.reason == "missing-signature"


def test_wrong_key_refused_typed():
    signed = sign_control_mutation(_entry(), key=_KEY)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation(signed, key=_OTHER_KEY)
    assert excinfo.value.reason == "key-mismatch"


def test_replayed_signature_across_action_or_target_refused():
    signed_pause_p1 = sign_control_mutation(_entry("pause", "p1"), key=_KEY)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation(
            signed_pause_p1, key=_KEY, expected_action="stop", expected_target="p1")
    assert excinfo.value.reason == "action-mismatch"
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation(
            signed_pause_p1, key=_KEY, expected_action="pause", expected_target="p2")
    assert excinfo.value.reason == "target-mismatch"


@pytest.mark.parametrize("entry,reason", [
    ({}, "missing-action"),
    (_entry(action="resume"), "unknown-action"),
    ({k: v for k, v in _entry().items() if k != "target"}, "missing-target"),
    ({k: v for k, v in _entry().items() if k != "approver"}, "missing-approver"),
    ({k: v for k, v in _entry().items() if k != "issued_at"}, "missing-issued-at"),
])
def test_malformed_entries_refused_when_signing(entry, reason):
    with pytest.raises(ControlMutationGuardError) as excinfo:
        sign_control_mutation(entry, key=_KEY)
    assert excinfo.value.reason == reason


def test_weak_or_missing_key_fails_closed(monkeypatch):
    monkeypatch.delenv(CONTROL_MUTATION_KEY_ENV, raising=False)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        sign_control_mutation(_entry())
    assert excinfo.value.reason == "missing-key"
    with pytest.raises(ControlMutationGuardError) as excinfo:
        sign_control_mutation(_entry(), key=b"short")
    assert excinfo.value.reason == "weak-key"
    signed = sign_control_mutation(_entry(), key=_KEY)
    with pytest.raises(ControlMutationGuardError):
        verify_control_mutation(signed, key=b"short")


def test_env_key_is_the_dedicated_concept(monkeypatch):
    monkeypatch.setenv(CONTROL_MUTATION_KEY_ENV, _KEY.decode())
    signed = sign_control_mutation(_entry("circuit-reset", "p9"))
    assert verify_control_mutation(signed)
    assert require_signed_control_mutation(
        signed, expected_action="circuit-reset", expected_target="p9")["target"] == "p9"


class _FakeHitlClient:
    """Records AnswerRequest calls through the real HITL client seam shape."""

    def __init__(self) -> None:
        self.requests: list = []

    def record_answer(self, request):
        self.requests.append(request)
        return request


def test_verified_mutation_anchors_through_hitl_client_seam():
    client = _FakeHitlClient()
    signed = make_signed_control_mutation("stop", "p1", "operator-1", "2026-12-22T00:00:00Z", key=_KEY)
    anchor_signed_control_mutation(signed, client=client, key=_KEY)
    (request,) = client.requests
    assert request.item_id == "control-mutation:stop:p1"
    assert request.approver == "operator-1"
    assert request.answer == f"sig:{signed['sig']}"
    assert request.idempotency_key.startswith("control-mutation:stop:p1:")


def test_anchor_refuses_unsigned_before_any_write():
    client = _FakeHitlClient()
    with pytest.raises(ControlMutationGuardError) as excinfo:
        anchor_signed_control_mutation(_entry(), client=client, key=_KEY)
    assert excinfo.value.reason == "missing-signature"
    assert client.requests == []
