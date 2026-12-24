"""U10: graph-quality findings as phase-exit guards — sign/verify/refuse (ephemeral keys only)."""
from __future__ import annotations

import pytest

from swarm.errors import ErrorCode
from swarm.graph_finding_guard import (
    GraphFindingGuardError,
    anchor_signed_finding,
    require_phase_exit,
    sign_finding,
    verify_finding,
)
from swarm.hitl_ledger_store import (
    AnswerRequest, HitlDecision, answer_approval_token,
    approval_token, ledger_content_digest, migrate_approval_token,
)

_LEDGER_KEY = b"ledger-ephemeral-key-0123456789"
def _legacy_token(key, who: str) -> str:
    """Pre-binding legacy token, replicated via the raw record hash:
    approval_token() no longer mints unbound tokens."""
    from swarm.hitl_ledger_store import _record_hash
    raw = key.encode("utf-8") if isinstance(key, str) else key
    return _record_hash({"approver": who, "purpose": "hitl-approval-token"}, raw.strip().lower())


_PROOF = _legacy_token(_LEDGER_KEY, "alice")

# Ephemeral per-test keys: never production values, never the public dev key.
_KEY = b"u10-ephemeral-key-0123456789ab"
_OTHER_KEY = b"u10-other-ephemeral-key-9876"


def _finding(fid: str = "GQ-1") -> dict:
    return {"id": fid, "severity": "info", "summary": "graph is clean"}


def _bound(signed: dict, approver: str = "alice", ledger_key=_LEDGER_KEY, store_id=None) -> str:
    """Bound approver proof for one specific signed finding (F-50: unbound refused)."""
    fid, sig = signed["id"], signed["sig"]
    return answer_approval_token(
        ledger_key, approver, item_id=f"graph-finding:{fid}",
        answer=f"sig:{sig}", idempotency_key=f"graph-finding:{fid}:{sig}",
        store_id=store_id)


def _bound_map(findings, approver: str = "alice", ledger_key=_LEDGER_KEY) -> dict:
    return {f["id"]: _bound(f, approver, ledger_key) for f in findings}


def test_valid_signed_finding_exits_clean():
    signed = sign_finding(_finding(), key=_KEY)
    assert verify_finding(signed, key=_KEY)
    client = _FakeHitlClient()
    receipt = require_phase_exit([signed], key=_KEY, hitl_client=client, approver="alice",
                                 approver_proof=_bound(signed), expected_finding_ids=("GQ-1",))
    assert receipt.verified_finding_ids == ("GQ-1",)
    assert receipt.anchored is True
    verify_only = require_phase_exit([signed], key=_KEY)
    assert verify_only.verified_finding_ids == ("GQ-1",) and verify_only.anchored is False
    assert require_phase_exit([signed], key=_KEY, hitl_client=_FakeHitlClient(),
                              approver="alice", approver_proof=_bound(signed)).anchored is True
    assert require_phase_exit([], key=_KEY, hitl_client=_FakeHitlClient(), approver="alice",
                              approver_proof=_bound(signed), expected_finding_ids=()).verified_finding_ids == ()


def test_signing_does_not_mutate_input_and_strips_old_sig():
    finding = _finding()
    signed = sign_finding(finding, key=_KEY)
    assert "sig" not in finding and "key_id" not in finding
    assert sign_finding({"sig": "stale", **_finding()}, key=_KEY)["sig"] == signed["sig"]


def test_tampered_body_refused_typed():
    signed = sign_finding(_finding(), key=_KEY)
    tampered = {**signed, "summary": "graph is clean!"}
    assert not verify_finding(tampered, key=_KEY)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([tampered], key=_KEY)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert excinfo.value.finding_id == "GQ-1"
    assert excinfo.value.reason == "tampered"


def test_wrong_key_refused_typed():
    signed = sign_finding(_finding(), key=_KEY)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([signed], key=_OTHER_KEY)
    assert excinfo.value.finding_id == "GQ-1"
    assert excinfo.value.reason == "key-mismatch"


def test_missing_signature_refused_typed():
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([_finding()], key=_KEY)
    assert excinfo.value.finding_id == "GQ-1"
    assert excinfo.value.reason == "missing-signature"


def test_missing_id_refused_typed():
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([{"severity": "info"}], key=_KEY)
    assert excinfo.value.reason == "missing-id"


def test_weak_or_missing_key_fails_closed(monkeypatch):
    monkeypatch.delenv("SWARM_GRAPH_FINDING_KEY", raising=False)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        sign_finding(_finding())
    assert excinfo.value.code is ErrorCode.E_DEP
    assert excinfo.value.reason == "missing-key"
    with pytest.raises(GraphFindingGuardError) as excinfo:
        sign_finding(_finding(), key=b"dev-insecure-key")
    assert excinfo.value.reason == "weak-key"
    with pytest.raises(GraphFindingGuardError):
        verify_finding(sign_finding(_finding(), key=_KEY), key=b"short")


def test_env_key_is_the_dedicated_concept(monkeypatch):
    monkeypatch.setenv("SWARM_GRAPH_FINDING_KEY", _KEY.decode())
    signed = sign_finding(_finding())
    assert require_phase_exit([signed], hitl_client=_FakeHitlClient(), approver="alice",
                              approver_proof=_bound(signed), expected_finding_ids=("GQ-1",)).verified_finding_ids == ("GQ-1",)


class _FakeHitlClient:
    """Records AnswerRequest calls, backed by a real HitlLedgerStore.

    The guard only accepts persistence proof re-read from a real store, so
    this fake delegates to one (in a temp dir) instead of fabricating
    hash-chained decisions itself; subclasses that override record_answer
    without delegating therefore correctly fail the anchored proof.
    """

    def __init__(self, item_ids: tuple[str, ...] = ("graph-finding:GQ-1", "graph-finding:GQ-2")) -> None:
        import tempfile
        import weakref
        from pathlib import Path

        from swarm.hitl_ledger import HitlItem, HitlLedger
        from swarm.hitl_ledger_store import HitlLedgerStore

        self.requests: list[AnswerRequest] = []
        self.decisions: dict[str, HitlDecision] = {}
        self._tmpdir = tempfile.TemporaryDirectory()
        weakref.finalize(self, self._tmpdir.cleanup)
        self.store = HitlLedgerStore(
            Path(self._tmpdir.name) / "ledger.jsonl", signing_key=_LEDGER_KEY,
            authorized_approvers={"alice", "bob"})
        self._HitlItem = HitlItem
        self._HitlLedger = HitlLedger
        # Mirror production: items must pre-exist before the guard anchors.
        self.pre_migrate_items(item_ids)

    def close(self) -> None:
        self._tmpdir.cleanup()

    def pre_migrate_items(self, item_ids) -> None:
        if not item_ids:
            return
        ledger = self._HitlLedger(items=[self._HitlItem(
            id=i, phase="phase", header="h", question="q", why="w",
            options=[], default="", blocking=False) for i in item_ids], phase_blockers={})
        self.store.migrate_ledger(ledger, migrator="alice",
                                  migrator_proof=migrate_approval_token(
                                      _LEDGER_KEY, "alice",
                                      ledger_digest=f"{ledger_content_digest(ledger)}:{self.store.path.resolve()}"))

    def pre_migrate_item(self, item_id: str) -> None:
        self.pre_migrate_items((item_id,))

    def record_answer(self, request: AnswerRequest) -> HitlDecision:
        self.requests.append(request)
        # No auto-migration: delegate to the store exactly like the real
        # HitlLedgerClient, so unknown items fail as in production.
        decision = self.store.record_answer(
            request.item_id, request.answer, request.approver, request.idempotency_key,
            approver_proof=request.approver_proof)
        self.decisions[request.item_id] = decision
        return decision


def test_verified_findings_anchor_through_hitl_client_seam():
    signed = sign_finding(_finding(), key=_KEY)
    client = _FakeHitlClient()
    receipt = require_phase_exit([signed], key=_KEY, hitl_client=client, approver="alice",
                                 approver_proof=_bound(signed), expected_finding_ids=("GQ-1",))
    assert receipt.anchored is True
    assert len(client.requests) == 1
    request = client.requests[0]
    assert request.item_id == "graph-finding:GQ-1"
    assert request.answer == f"sig:{signed['sig']}"
    assert request.approver == "alice"
    assert request.idempotency_key == f"graph-finding:GQ-1:{signed['sig']}"


def test_fabricated_record_against_empty_store_is_not_anchored():
    """F-40: hash-valid fabricated outcome bound to a real-but-empty store proves nothing."""
    from swarm.graph_finding_guard import _record_anchors_finding
    from swarm.hitl_ledger_store import _attestation, _record_hash

    signed = sign_finding(_finding(), key=_KEY)
    sig = signed["sig"]
    fid = "GQ-1"
    idem = f"graph-finding:{fid}:{sig}"
    payload = {"kind": "answer", "idempotency_key": idem, "item_id": f"graph-finding:{fid}",
               "answer": f"sig:{sig}", "approver": "alice"}
    att = _attestation(_LEDGER_KEY, "alice", payload)
    body = {"seq": 1, "prev_hash": "0" * 64, **payload, "attestation": att}
    outcome = {**payload, "seq": 1, "prev_hash": "0" * 64,
               "hash": _record_hash(body, _LEDGER_KEY), "attestation": att}
    client = _FakeHitlClient()  # real store, nothing persisted
    assert _record_anchors_finding(outcome, fid=fid, sig=sig, approver="alice",
                                   idempotency_key=idem, ledger_key=_LEDGER_KEY,
                                   client=client) is False


def test_preexisting_empty_ledger_file_is_refused(tmp_path):
    """F-53: a pre-existing empty file with no sidecars may be a truncated
    ledger whose sidecars were deleted; the read path must refuse, not
    bootstrap it as fresh. (Files _locked itself just created bootstrap.)"""
    from swarm.hitl_ledger_store import HitlLedgerStore, HitlStoreCorruptError

    path = tmp_path / "ledger.jsonl"
    path.touch()
    store = HitlLedgerStore(path, signing_key=_LEDGER_KEY, authorized_approvers={"alice"})
    with pytest.raises(HitlStoreCorruptError):
        store.get_answer("graph-finding:GQ-1")


def test_anchor_requires_verified_signed_finding_and_approver():
    client = _FakeHitlClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(_finding(), client=client, approver="alice")
    assert excinfo.value.reason == "missing-signature"
    signed = sign_finding(_finding(), key=_KEY)
    with pytest.raises(GraphFindingGuardError):
        require_phase_exit([signed], key=_KEY, hitl_client=client)


def test_anchor_refuses_forged_or_wrong_key_finding():
    client = _FakeHitlClient()
    forged = {**sign_finding(_finding(), key=_KEY), "sig": "0" * 64}
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(forged, client=client, approver="alice", key=_KEY)
    assert excinfo.value.reason == "tampered"
    wrong_key = sign_finding(_finding(), key=_OTHER_KEY)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(wrong_key, client=client, approver="alice", key=_KEY)
    assert excinfo.value.reason == "key-mismatch"
    assert client.requests == []


def test_whitespace_padded_key_is_same_key():
    padded = b"  " + _KEY + b"\n"
    assert sign_finding(_finding(), key=padded) == sign_finding(_finding(), key=_KEY)


class _FailSecondClient(_FakeHitlClient):
    def record_answer(self, request: AnswerRequest) -> AnswerRequest:
        if len(self.requests) == 1:
            raise RuntimeError("store unavailable")
        return super().record_answer(request)


def test_partial_anchoring_failure_names_anchored_ids():
    findings = [sign_finding(_finding("GQ-1"), key=_KEY), sign_finding(_finding("GQ-2"), key=_KEY)]
    client = _FailSecondClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit(findings, key=_KEY, hitl_client=client, approver="alice",
                           approver_proof=_bound_map(findings), expected_finding_ids=("GQ-1", "GQ-2"))
    assert excinfo.value.reason == "anchor-failed"
    assert excinfo.value.finding_id == "GQ-2"
    assert excinfo.value.anchored_finding_ids == ("GQ-1",)
    assert [r.item_id for r in client.requests] == ["graph-finding:GQ-1"]


class _NoRecordClient(_FakeHitlClient):
    """Seam that refuses/dedupes a re-anchor without raising: returns no record."""

    def record_answer(self, request: AnswerRequest) -> None:
        self.requests.append(request)
        return None


class _StaleRecordClient(_FakeHitlClient):
    """Seam that dedupes to the previous record without raising."""

    def record_answer(self, request: AnswerRequest) -> AnswerRequest:
        self.requests.append(request)
        return AnswerRequest(
            item_id=request.item_id, answer="sig:" + "0" * 64,
            approver=request.approver, approver_proof=request.approver_proof,
            idempotency_key=request.idempotency_key)


def test_empty_batch_is_never_anchored():
    client = _FakeHitlClient()
    receipt = require_phase_exit([], key=_KEY, hitl_client=client, approver="alice",
                                 approver_proof=_PROOF, expected_finding_ids=())  # no findings: proof unused
    assert receipt.anchored is False
    assert client.requests == []


def test_unproven_anchor_outcomes_refuse_phase_exit():
    # F-1: anchoring requested but outcome proves nothing -> typed refusal,
    # never a successful receipt with anchored=False.
    signed = sign_finding(_finding(), key=_KEY)
    for client in (_NoRecordClient(), _StaleRecordClient()):
        with pytest.raises(GraphFindingGuardError) as excinfo:
            require_phase_exit([signed], key=_KEY, hitl_client=client, approver="alice",
                               approver_proof=_bound(signed), expected_finding_ids=("GQ-1",))
        assert excinfo.value.reason == "anchor-failed"
        assert excinfo.value.finding_id == "GQ-1"
        assert excinfo.value.anchored_finding_ids == ()


class _BareTrueClient(_FakeHitlClient):
    def record_answer(self, request):  # type: ignore[override]
        self.requests.append(request)
        return True


class _StatusStringClient(_FakeHitlClient):
    def record_answer(self, request):  # type: ignore[override]
        self.requests.append(request)
        return "answered"


class _FlagOnlyClient(_FakeHitlClient):
    def record_answer(self, request):  # type: ignore[override]
        self.requests.append(request)
        return {"item_id": request.item_id, "approver": request.approver,
                "anchored": True, "status": "recorded"}


def test_unbound_anchor_outcomes_are_not_proof():
    # F-2: bare True / status string / flag-only outcomes carry no fid+sig
    # binding, so they must not count as anchored for this finding.
    signed = sign_finding(_finding(), key=_KEY)
    for client in (_BareTrueClient(), _StatusStringClient(), _FlagOnlyClient()):
        with pytest.raises(GraphFindingGuardError) as excinfo:
            require_phase_exit([signed], key=_KEY, hitl_client=client, approver="alice",
                               approver_proof=_bound(signed), expected_finding_ids=("GQ-1",))
        assert excinfo.value.reason == "anchor-failed"
        assert excinfo.value.anchored_finding_ids == ()


def test_duplicate_finding_ids_refused_before_anchoring():
    # F-3: same id, different content/sig — both verify, batch is ambiguous.
    first = sign_finding(_finding("GQ-1"), key=_KEY)
    second = sign_finding({"id": "GQ-1", "severity": "critical", "summary": "changed"}, key=_KEY)
    assert verify_finding(first, key=_KEY) and verify_finding(second, key=_KEY)
    client = _FakeHitlClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([first, second], key=_KEY, hitl_client=client, approver="alice")
    assert excinfo.value.reason == "duplicate-finding-id"
    assert excinfo.value.finding_id == "GQ-1"
    assert client.requests == []


def test_expected_ids_bind_completeness():
    # F-4: empty/subset batches refuse when a complete expected set is bound;
    # a retry of only the already-anchored prefix must not exit clean.
    findings = [sign_finding(_finding("GQ-1"), key=_KEY), sign_finding(_finding("GQ-2"), key=_KEY)]
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([], key=_KEY, expected_finding_ids=("GQ-1", "GQ-2"))
    assert excinfo.value.reason == "incomplete-findings"
    client = _FakeHitlClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit(findings[:1], key=_KEY, hitl_client=client, approver="alice",
                           expected_finding_ids=("GQ-1", "GQ-2"))
    assert excinfo.value.reason == "incomplete-findings"
    assert client.requests == []
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit(findings, key=_KEY, expected_finding_ids=("GQ-1",))
    assert excinfo.value.reason == "incomplete-findings"
    receipt = require_phase_exit(findings, key=_KEY, hitl_client=_FakeHitlClient(), approver="alice",
                                 approver_proof=_bound_map(findings), expected_finding_ids=("GQ-2", "GQ-1"))
    assert receipt.verified_finding_ids == ("GQ-1", "GQ-2")


def test_phase_and_repository_binding():
    # F-4: findings from another phase/repository (or missing the binding
    # fields) refuse when the caller binds phase/repository.
    body = {"id": "GQ-1", "severity": "info", "summary": "s", "phase": "build", "repository": "swarm"}
    signed = sign_finding(body, key=_KEY)
    receipt = require_phase_exit([signed], key=_KEY, phase="build", repository="swarm",
                                 hitl_client=_FakeHitlClient(), approver="alice",
                                 approver_proof=_bound(signed), expected_finding_ids=("GQ-1",))
    assert receipt.verified_finding_ids == ("GQ-1",)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([signed], key=_KEY, phase="release")
    assert excinfo.value.reason == "phase-mismatch"
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([signed], key=_KEY, repository="other")
    assert excinfo.value.reason == "repository-mismatch"
    unbound = sign_finding(_finding(), key=_KEY)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([unbound], key=_KEY, phase="build")
    assert excinfo.value.reason == "phase-mismatch"


def test_anchor_signed_finding_validates_approver_and_generates_proof():
    signed = sign_finding(_finding(), key=_KEY)
    client = _FakeHitlClient()
    for bad_approver in ("", "   "):
        with pytest.raises(GraphFindingGuardError) as excinfo:
            anchor_signed_finding(signed, client=client, approver=bad_approver, key=_KEY)
        assert excinfo.value.reason == "missing-approver"
    assert client.requests == []
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(signed, client=client, approver="alice", key=_KEY)
    assert excinfo.value.reason == "bad-approver-proof"
    # F-50: the legacy unbound token is refused, never transformed/minted.
    with pytest.raises(GraphFindingGuardError) as unbound_exc:
        anchor_signed_finding(signed, client=client, approver="alice", approver_proof=_PROOF, key=_KEY)
    assert unbound_exc.value.reason == "bad-approver-proof"
    assert client.requests == []
    anchor_signed_finding(signed, client=client, approver="alice", approver_proof=_bound(signed), key=_KEY)
    assert client.requests[0].approver_proof == _bound(signed, store_id=str(client.store.path.resolve()))
    assert client.requests[0].approver_proof != _PROOF
    # A bogus proof is refused typed by the guard before the seam is called.
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(signed, client=client, approver="alice",
                              approver_proof="bogus-proof", key=_KEY,
                              ledger_signing_key=b"ledger-ephemeral-key-0123456789")
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert excinfo.value.reason == "bad-approver-proof"
    assert len(client.requests) == 1


def test_anchor_helper_reverifies_signature_at_anchor_time():
    from swarm.graph_finding_guard import _anchor_verified_finding

    signed = sign_finding(_finding(), key=_KEY)
    tampered = {**signed, "summary": "changed after verification"}
    client = _FakeHitlClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        _anchor_verified_finding(tampered, key_bytes=_KEY, client=client, approver="alice")
    assert excinfo.value.reason == "tampered"
    assert client.requests == []


def test_idempotency_key_uses_full_signature_and_distinguishes_resigned():
    first = sign_finding(_finding("GQ-1"), key=_KEY)
    resigned = sign_finding(
        {"id": "GQ-1", "severity": "info", "summary": "changed"}, key=_KEY)
    assert first["sig"] != resigned["sig"]
    client = _FakeHitlClient()
    anchor_signed_finding(first, client=client, approver="alice", approver_proof=_bound(first), key=_KEY)
    # A resigned finding is a different answer for the same item: the real
    # store's exactly-one rule refuses it on this client, so use a fresh
    # client to observe its distinct idempotency key.
    resigned_client = _FakeHitlClient()
    anchor_signed_finding(resigned, client=resigned_client, approver="alice", approver_proof=_bound(resigned), key=_KEY)
    anchor_signed_finding(first, client=client, approver="alice", approver_proof=_bound(first), key=_KEY)
    keys = [client.requests[0].idempotency_key, resigned_client.requests[0].idempotency_key,
            client.requests[1].idempotency_key]
    assert keys[0] == f"graph-finding:GQ-1:{first['sig']}"
    assert keys[1] == f"graph-finding:GQ-1:{resigned['sig']}"
    assert keys[0] != keys[1]
    assert keys[2] == keys[0]


def test_formerly_shipped_public_keys_rejected():
    for weak in (b"test-signing-key-0123456789abcdef", b"runtime-signing-key-9f27c1a8b4d64e01",
                 b"test-signing-key-deadbeefcafe1234", b"runtime-signing-key-0123456789abcdef"):
        with pytest.raises(GraphFindingGuardError) as excinfo:
            sign_finding(_finding(), key=weak)
        assert excinfo.value.reason == "weak-key"


def test_non_string_approver_is_typed_error_not_attribute_error():
    signed = sign_finding(_finding(), key=_KEY)
    with pytest.raises(GraphFindingGuardError) as excinfo:
        require_phase_exit([signed], key=_KEY, hitl_client=_FakeHitlClient(), approver=123)  # type: ignore[arg-type]
    assert excinfo.value.reason == "missing-approver"


def test_anchoring_with_separated_ledger_key(tmp_path):
    from swarm.hitl_ledger_store import HitlLedgerStore, approval_token

    ledger_key = b"ledger-ephemeral-key-0123456789"
    assert ledger_key != _KEY
    signed = sign_finding(_finding(), key=_KEY)
    client = _FakeHitlClient()
    receipt = require_phase_exit([signed], key=_KEY, hitl_client=client, approver="alice",
                                 approver_proof=_bound(signed, ledger_key=ledger_key),
                                 expected_finding_ids=("GQ-1",),
                                 ledger_signing_key=ledger_key)
    assert receipt.anchored is True
    assert client.requests[0].approver_proof == _bound(signed, ledger_key=ledger_key, store_id=str(client.store.path.resolve()))
    assert client.requests[0].approver_proof != _legacy_token(ledger_key, "alice")
    assert client.requests[0].approver_proof != _legacy_token(_KEY, "alice")
    client2 = _FakeHitlClient()
    anchor_signed_finding(signed, client=client2, approver="alice", key=_KEY,
                          approver_proof=_bound(signed, ledger_key=ledger_key))
    assert len(client2.requests) == 1
    # Padded ledger keys are the same key in the store and in tokens.
    store = HitlLedgerStore(tmp_path / "ledger.jsonl", signing_key=b"  " + ledger_key + b"\n")
    assert store._key() == ledger_key
    assert _legacy_token(b"  " + ledger_key + b"\n", "alice") == _legacy_token(ledger_key, "alice")


class _KeylessForgingClient:
    """No store/key: fabricates a store-shaped outcome echoing the finding."""

    def __init__(self) -> None:
        self.requests: list[AnswerRequest] = []

    def record_answer(self, request: AnswerRequest) -> dict:
        self.requests.append(request)
        return {"item_id": request.item_id, "answer": request.answer,
                "approver": request.approver, "idempotency_key": request.idempotency_key,
                "seq": 1, "prev_hash": "a" * 64, "hash": "b" * 64}


def test_keyless_fake_client_cannot_forge_anchored_receipt(monkeypatch):
    # F-30: a stub client with no resolvable ledger key / real store must
    # fail closed before any receipt, despite a fully-bound fake outcome.
    for var in ("SWARM_HITL_LEDGER_KEY", "SWARM_SIGNING_KEY"):
        monkeypatch.delenv(var, raising=False)
    signed = sign_finding(_finding(), key=_KEY)
    client = _KeylessForgingClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(signed, client=client, approver="alice",  # type: ignore[arg-type]
                              approver_proof=_PROOF, key=_KEY)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert excinfo.value.reason == "missing-key"
    assert client.requests == []


def test_surrogate_proof_is_typed_refusal_not_raw_unicode_error():
    # F-31: lone-surrogate proofs refuse typed (E-POLICY) on every path.
    signed = sign_finding(_finding(), key=_KEY)
    client = _FakeHitlClient()
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(signed, client=client, approver="alice",
                              approver_proof="\ud800bogus", key=_KEY)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert excinfo.value.reason == "bad-approver-proof"
    assert client.requests == []
    from swarm.errors import SwarmError
    from swarm.hitl_ledger import HitlItem, HitlLedger
    ledger = HitlLedger(items=[HitlItem(
        id="item-1", phase="p", header="h", question="q", why="w",
        options=[], default="", blocking=False)], phase_blockers={})
    with pytest.raises(SwarmError) as store_exc:
        client.store.record_answer("item-1", "yes", "alice", "k1",
                                   approver_proof="\ud800bogus")
    assert store_exc.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as mig_exc:
        client.store.migrate_ledger(ledger, migrator="alice",
                                    migrator_proof="\ud800bogus")
    assert mig_exc.value.code is ErrorCode.E_POLICY


def test_bound_proof_cannot_be_replayed_for_another_item_or_purpose():
    # F-32: a proof observed for one item/answer cannot be replayed for a
    # different item, nor reused as a migrator proof (and vice versa).
    from swarm.errors import SwarmError
    from swarm.hitl_ledger import HitlItem, HitlLedger
    client = _FakeHitlClient()
    ledger = HitlLedger(items=[
        HitlItem(id="item-1", phase="p", header="h", question="q", why="w",
                 options=[], default="", blocking=False),
        HitlItem(id="item-2", phase="p", header="h", question="q", why="w",
                 options=[], default="", blocking=False),
    ], phase_blockers={})
    client.store.migrate_ledger(ledger, migrator="alice",
                                migrator_proof=migrate_approval_token(
                                    _LEDGER_KEY, "alice",
                                    ledger_digest=f"{ledger_content_digest(ledger)}:{client.store.path.resolve()}"))
    observed = answer_approval_token(_LEDGER_KEY, "alice", item_id="item-1",
                                     answer="yes", idempotency_key="k1",
                                     store_id=str(client.store.path.resolve()))
    with pytest.raises(SwarmError) as excinfo:
        client.store.record_answer("item-2", "yes", "alice", "k2",
                                   approver_proof=observed)
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:
        client.store.migrate_ledger(ledger, migrator="alice", migrator_proof=observed)
    assert excinfo.value.code is ErrorCode.E_POLICY
    # The legacy unbound token is likewise not a valid store proof anymore.
    with pytest.raises(SwarmError) as excinfo:
        client.store.record_answer("item-1", "yes", "alice", "k1",
                                   approver_proof=_PROOF)
    assert excinfo.value.code is ErrorCode.E_POLICY
    decision = client.store.record_answer("item-1", "yes", "alice", "k1",
                                          approver_proof=observed)
    assert decision.answer == "yes" and not decision.already_recorded


class _StubTransportClient:
    """Non-None transport, no store/key: fabricates a bound-looking record."""

    def __init__(self) -> None:
        self.transport = object()
        self.requests: list[AnswerRequest] = []

    def record_answer(self, request: AnswerRequest) -> dict:
        self.requests.append(request)
        return {"item_id": request.item_id, "answer": request.answer,
                "approver": request.approver, "idempotency_key": request.idempotency_key,
                "seq": 1, "prev_hash": "a" * 64, "hash": "b" * 64}


def test_stub_transport_without_ledger_key_cannot_forge_anchor(monkeypatch):
    # F-62: a fabricated transport outcome with no resolvable ledger key
    # must fail closed (no proof check, no hash recomputation possible).
    from swarm.graph_finding_guard import _record_anchors_finding

    for var in ("SWARM_HITL_LEDGER_KEY", "SWARM_SIGNING_KEY"):
        monkeypatch.delenv(var, raising=False)
    signed = sign_finding(_finding(), key=_KEY)
    sig = signed["sig"]
    fabricated = {"item_id": "graph-finding:GQ-1", "answer": f"sig:{sig}",
                  "approver": "alice", "idempotency_key": f"graph-finding:GQ-1:{sig}",
                  "seq": 1, "prev_hash": "a" * 64, "hash": "b" * 64}
    stub = _StubTransportClient()
    assert _record_anchors_finding(
        fabricated, fid="GQ-1", sig=sig, approver="alice",
        idempotency_key=f"graph-finding:GQ-1:{sig}", ledger_key=None,
        client=stub) is False
    with pytest.raises(GraphFindingGuardError) as excinfo:
        anchor_signed_finding(signed, client=stub, approver="alice",  # type: ignore[arg-type]
                              approver_proof=_bound(signed), key=_KEY)
    assert excinfo.value.code is ErrorCode.E_DEP
    assert excinfo.value.reason == "missing-key"
    assert stub.requests == []


def test_reserved_migrate_prefix_case_insensitive_on_write():
    # F-63: Migrate:x (even with a valid bound proof) is E_INPUT reserved,
    # matching the case-insensitive read-side rejection in _validate_record.
    from swarm.errors import SwarmError

    client = _FakeHitlClient()
    proof = answer_approval_token(
        _LEDGER_KEY, "alice", item_id="graph-finding:GQ-1", answer="yes",
        idempotency_key="Migrate:x")
    with pytest.raises(SwarmError) as excinfo:
        client.store.record_answer("graph-finding:GQ-1", "yes", "alice", "Migrate:x",
                                   approver_proof=proof)
    assert excinfo.value.code is ErrorCode.E_INPUT
