"""U40: signed pause/stop/circuit-reset entries — sign/verify/refuse (ephemeral keys only)."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from swarm.control_mutation_guard import (
    CONTROL_MUTATION_ACTIONS,
    CONTROL_MUTATION_KEY_ENV,
    ControlMutationGuardError,
    anchor_signed_control_mutation,
    canonical_control_mutation_bytes,
    control_mutation_key_id,
    make_signed_control_mutation,
    require_signed_control_mutation,
    sign_control_mutation,
    verify_control_mutation,
)
from swarm.errors import ErrorCode
from swarm.hitl_ledger_store import answer_approval_token, approval_token, ledger_content_digest, migrate_approval_token

# Ephemeral random per-run keys: never shipped, never production values.
_KEY = secrets.token_hex(32).encode()
_OTHER_KEY = secrets.token_hex(32).encode()
_LEDGER_KEY = secrets.token_hex(32).encode()
_APPROVER_KEY = secrets.token_hex(32).encode()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _entry(action: str = "pause", target: str = "p1") -> dict:
    return {
        "action": action,
        "target": target,
        "approver": "operator-1",
        "issued_at": _iso(_now()),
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
    former_derived = hashlib.sha256(b"u40-ephemeral-seed-control-mutation").hexdigest().encode()
    for public_key in (b"u40-ephemeral-key-0123456789ab", b"test-control-mutation-key-0123456789", former_derived, b"runtime-signing-key-9f27c1a8b4d64e01", b"test-signing-key-0123456789abcdef"):
        with pytest.raises(ControlMutationGuardError) as excinfo:
            sign_control_mutation(_entry(), key=public_key)
        assert excinfo.value.reason == "weak-key"
    signed = sign_control_mutation(_entry(), key=_KEY)
    # verify_* is a pure predicate: weak/missing keys return False, not raise.
    assert verify_control_mutation(signed, key=b"short") is False
    assert verify_control_mutation(signed) is False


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



def _legacy_token(key, who: str) -> str:
    """Pre-binding legacy token via the raw record hash (the public
    approval_token() no longer mints unbound tokens)."""
    from swarm.hitl_ledger_store import _record_hash
    raw = key.encode("utf-8") if isinstance(key, str) else key
    return _record_hash({"approver": who, "purpose": "hitl-approval-token"}, raw.strip().lower())

def test_verified_mutation_anchors_through_hitl_client_seam(monkeypatch):
    monkeypatch.setenv("SWARM_CONTROL_MUTATION_APPROVER_KEY_IDS", f"operator-1:{hashlib.sha256(_APPROVER_KEY).hexdigest()[:16]}")
    client = _FakeHitlClient()
    signed = make_signed_control_mutation("stop", "p1", "operator-1", _iso(_now()), key=_KEY)
    anchor_signed_control_mutation(signed, client=client, key=_KEY, ledger_key=_LEDGER_KEY, approver_key=_APPROVER_KEY, approver_key_id=hashlib.sha256(_APPROVER_KEY).hexdigest()[:16])
    (request,) = client.requests
    assert request.item_id == "control-mutation:stop:p1"
    assert request.approver == "operator-1"
    # Proof is exactly what the real store verifies: the bound
    # answer_approval_token over item/answer/idempotency key (the fake
    # client exposes no store, so no store_id binding) (F-80/F-81).
    assert request.approver_proof == answer_approval_token(
        _LEDGER_KEY, "operator-1", item_id=request.item_id,
        answer=request.answer, idempotency_key=request.idempotency_key)
    assert request.approver_proof != _legacy_token(_KEY, "operator-1")
    assert len(request.approver_proof) == 64
    assert request.answer == f"sigfp:{hashlib.sha256(signed['sig'].encode()).hexdigest()}"
    assert signed["sig"] not in request.answer
    assert request.idempotency_key.startswith("control-mutation:stop:p1:")


def test_anchor_succeeds_against_real_hitl_store(tmp_path, monkeypatch):
    # F-80: the minted proof must satisfy the real HitlLedgerStore.
    monkeypatch.setenv("SWARM_CONTROL_MUTATION_APPROVER_KEY_IDS", f"operator-1:{hashlib.sha256(_APPROVER_KEY).hexdigest()[:16]}")
    from swarm.hitl_ledger import HitlItem, HitlLedger
    from swarm.hitl_ledger_store import HitlLedgerClient, HitlLedgerStore

    _ledger = HitlLedger(items=[HitlItem(
        id="control-mutation:stop:p1", phase="p", header="h", question="q",
        why="w", options=[], default="", blocking=False)])
    _store_path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(
        _store_path, signing_key=_LEDGER_KEY,
        authorized_approvers={"operator-1"}, migrator="operator-1",
        migrator_proof=migrate_approval_token(
            _LEDGER_KEY, "operator-1",
            ledger_digest=f"{ledger_content_digest(_ledger)}:{_store_path.resolve()}"))
    store.migrate_ledger(_ledger)
    signed = make_signed_control_mutation("stop", "p1", "operator-1", _iso(_now()), key=_KEY)
    decision = anchor_signed_control_mutation(
        signed, client=HitlLedgerClient(store), key=_KEY, ledger_key=_LEDGER_KEY,
        approver_key=_APPROVER_KEY)
    assert decision.approver == "operator-1"
    assert decision.already_recorded is False


def test_anchor_without_ledger_key_fails_closed_before_write():
    client = _FakeHitlClient()
    signed = make_signed_control_mutation("stop", "p1", "operator-1", _iso(_now()), key=_KEY)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        anchor_signed_control_mutation(signed, client=client, key=_KEY)
    assert excinfo.value.reason == "missing-ledger-key"
    assert client.requests == []


def test_anchor_refuses_unsigned_before_any_write():
    client = _FakeHitlClient()
    with pytest.raises(ControlMutationGuardError) as excinfo:
        anchor_signed_control_mutation(_entry(), client=client, key=_KEY)
    assert excinfo.value.reason == "missing-signature"
    assert client.requests == []


def test_key_identity_ignores_surrounding_whitespace():
    padded = b"  " + _KEY + b"\n"
    assert control_mutation_key_id(padded) == control_mutation_key_id(_KEY)
    signed = sign_control_mutation(_entry(), key=padded)
    assert verify_control_mutation(signed, key=_KEY)
    assert verify_control_mutation(signed, key="  " + _KEY.decode() + " ")


def test_extra_fields_stripped_at_signing_and_refused_at_verify():
    signed = sign_control_mutation({**_entry(), "extra": "leak-me", "sig": "x"}, key=_KEY)
    assert "extra" not in signed
    out = require_signed_control_mutation(signed, key=_KEY)
    assert set(out) == {"action", "target", "approver", "issued_at", "key_id", "sig"}
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation({**signed, "extra": "leak-me"}, key=_KEY)
    assert excinfo.value.reason == "unexpected-field"
    assert not verify_control_mutation({**signed, "extra": 1}, key=_KEY)


def test_stale_future_and_unparseable_issued_at_refused():
    now = _now()
    stale = sign_control_mutation({**_entry(), "issued_at": _iso(now - timedelta(hours=2))}, key=_KEY)
    assert not verify_control_mutation(stale, key=_KEY, now=now)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation(stale, key=_KEY, now=now)
    assert excinfo.value.reason == "expired"
    future = sign_control_mutation({**_entry(), "issued_at": _iso(now + timedelta(hours=1))}, key=_KEY)
    assert not verify_control_mutation(future, key=_KEY, now=now)
    for bad_issued_at in (
        "not-a-time",
        _now().replace(tzinfo=None).isoformat(),
        _now().date().isoformat(),
        _iso(now)[:-1] + "z",
        "20260101T000000+0000",
        "2026-01-01T00:00:00+0000",
    ):
        with pytest.raises(ControlMutationGuardError) as excinfo:
            sign_control_mutation({**_entry(), "issued_at": bad_issued_at}, key=_KEY)
        assert excinfo.value.reason == "invalid-issued-at"
    fresh = sign_control_mutation(_entry(), key=_KEY)
    assert verify_control_mutation(fresh, key=_KEY, now=_now())


def test_anchor_refuses_caller_supplied_different_approver(monkeypatch):
    monkeypatch.setenv("SWARM_CONTROL_MUTATION_APPROVER_KEY_IDS", f"operator-1:{hashlib.sha256(_APPROVER_KEY).hexdigest()[:16]}")
    client = _FakeHitlClient()
    signed = make_signed_control_mutation("stop", "p1", "operator-1", _iso(_now()), key=_KEY)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        anchor_signed_control_mutation(
            signed, client=client, key=_KEY, ledger_key=_LEDGER_KEY, approver="victim-operator")
    assert excinfo.value.reason == "approver-mismatch"
    assert client.requests == []
    # naming the bound approver explicitly is accepted
    anchor_signed_control_mutation(
        signed, client=client, key=_KEY, ledger_key=_LEDGER_KEY, approver="operator-1", approver_key=_APPROVER_KEY, approver_key_id=hashlib.sha256(_APPROVER_KEY).hexdigest()[:16])
    assert client.requests[0].approver == "operator-1"


@pytest.mark.parametrize("field,value,reason", [
    ("action", 1, "missing-action"),
    ("target", ["p1"], "missing-target"),
    ("approver", 42, "missing-approver"),
    ("issued_at", 123, "missing-issued-at"),
])
def test_signing_refuses_non_string_signed_fields(field, value, reason):
    with pytest.raises(ControlMutationGuardError) as excinfo:
        sign_control_mutation({**_entry(), field: value}, key=_KEY)
    assert excinfo.value.reason == reason


def test_whitespace_padded_fields_are_canonicalised_at_signing():
    signed = sign_control_mutation(
        {**_entry(), "target": " p1 ", "approver": " operator-1 ",
         "issued_at": f" {_iso(_now())} "}, key=_KEY)
    assert signed["target"] == "p1" and signed["approver"] == "operator-1"
    out = require_signed_control_mutation(
        signed, key=_KEY, expected_action="pause", expected_target="p1")
    assert out["target"] == "p1"


def test_consumed_signature_set_makes_entry_single_use():
    signed = sign_control_mutation(_entry(), key=_KEY)
    consumed: set[str] = set()
    require_signed_control_mutation(signed, key=_KEY, consumed_sigs=consumed)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        require_signed_control_mutation(signed, key=_KEY, consumed_sigs=consumed)
    assert excinfo.value.reason == "replayed"
    # without a consumed set, offline verification stays repeatable
    assert require_signed_control_mutation(signed, key=_KEY)["sig"] == signed["sig"]


def test_anchor_never_extracts_ledger_key_from_client_store():
    class _Store:
        def _key(self):
            return _LEDGER_KEY

    client = _FakeHitlClient()
    client.store = _Store()  # duck-typed store-backed client: still no key extraction
    signed = make_signed_control_mutation("stop", "p1", "operator-1", _iso(_now()), key=_KEY)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        anchor_signed_control_mutation(signed, client=client, key=_KEY)
    assert excinfo.value.reason == "missing-ledger-key"
    assert client.requests == []


def test_canonical_bytes_mirror_jason_html_safe_escaping():
    signed = sign_control_mutation({**_entry(), "approver": "op<1>&\u00e9"}, key=_KEY)
    raw = canonical_control_mutation_bytes(signed)
    assert b"op\\u003c1\\u003e\\u0026" in raw
    assert "\u00e9".encode("utf-8") in raw
    assert verify_control_mutation(signed, key=_KEY)


def test_canonical_trim_and_escapes_mirror_elixir_white_space_and_jason():
    # U+001C-U+001F are NOT Unicode White_Space: preserved by both
    # String.trim (Elixir) and the guard's explicit trim set, unlike
    # argument-less str.strip(). U+0008/U+000C encode as \/
    # on both sides (Jason), never \b/\f.
    signed = sign_control_mutation(
        {**_entry(), "approver": "\x1cop\x08\x0c\x1f"}, key=_KEY)
    assert signed["approver"] == "\x1cop\x08\x0c\x1f"
    raw = canonical_control_mutation_bytes(signed)
    assert b"\\u001cop\\u0008\\u000c\\u001f" in raw
    assert verify_control_mutation(signed, key=_KEY)
    # True White_Space edges (NEL/NBSP) are trimmed on both sides.
    padded = sign_control_mutation(
        {**_entry(), "approver": "\x85\xa0op\xa0\x85"}, key=_KEY)
    assert padded["approver"] == "op"
    assert verify_control_mutation(padded, key=_KEY)
    # A literal backslash+b in the value is an escaped backslash in JSON,
    # never rewritten to \u000b-style escapes.
    literal = sign_control_mutation({**_entry(), "approver": "a\\b"}, key=_KEY)
    raw_literal = canonical_control_mutation_bytes(literal)
    assert b"a\\\\b" in raw_literal
    assert b"\\u0008" not in raw_literal
    assert verify_control_mutation(literal, key=_KEY)
    # DEL escapes as \u007f on both sides; lone surrogates are refused
    # at signing instead of diverging between Python and Jason.
    dele = sign_control_mutation({**_entry(), "approver": "op\x7f<>&"}, key=_KEY)
    raw_dele = canonical_control_mutation_bytes(dele)
    assert b"op\\u007f\\u003c\\u003e\\u0026" in raw_dele
    assert verify_control_mutation(dele, key=_KEY)
    with pytest.raises(ControlMutationGuardError) as excinfo:
        sign_control_mutation({**_entry(), "approver": "op\ud800x"}, key=_KEY)
    assert excinfo.value.reason == "unencodable"
