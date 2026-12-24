"""U33: signed binding receipts in task provenance — sign/verify/refuse (ephemeral keys only)."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm import binding_receipt as br  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402

# Ephemeral per-test keys: never production values, never the public dev key.
_KEY = b"u33-ephemeral-key-0123456789ab"
_OTHER_KEY = b"u33-other-ephemeral-key-9876"
_ISSUED_AT = 1_700_000_100.0
_FIELD = "notes.binding_receipt"


def _envelope(**overrides) -> dict:
    env = {
        "source": "realm-host",
        "operation": "lane.attach",
        "payload": {"lane": "alpha"},
        "deadline": 1_700_000_500.0,
    }
    env.update(overrides)
    return env


def _receipt(**overrides) -> dict:
    kwargs = {
        "task_id": "T-bind",
        "envelope": _envelope(),
        "producer": "a01-orchestrator",
        "issued_at": _ISSUED_AT,
        "key": _KEY,
    }
    kwargs.update(overrides)
    return br.sign_binding_receipt(**kwargs)


def _store(tmp_path, *, notes=None) -> TaskStore:
    store = TaskStore(tmp_path / "tasks.db")
    store.create(
        task_id="T-bind", correlation_id="corr-u33", capability="code.backend",
        title="bound task", notes=notes,
    )
    return store


def test_sign_then_verify_ok_and_shape_pinned():
    receipt = _receipt()
    assert set(receipt) == {
        "receipt_version", "task_id", "source", "operation", "deadline",
        "producer", "issued_at", "key_id", "sig",
    }
    assert receipt["receipt_version"] == "swarm-binding-receipt.v1"
    assert receipt["task_id"] == "T-bind"
    assert receipt["source"] == "realm-host"
    assert receipt["operation"] == "lane.attach"
    assert receipt["deadline"] == 1_700_000_500.0
    assert receipt["producer"] == "a01-orchestrator"
    assert receipt["issued_at"] == _ISSUED_AT
    assert receipt["key_id"] == br.binding_receipt_key_id(_KEY)
    assert len(receipt["sig"]) == 64
    assert br.verify_binding_receipt(receipt, key=_KEY) is True
    assert br.require_verified_binding_receipt(receipt, key=_KEY)["sig"] == receipt["sig"]


def test_iso_deadline_normalises_to_same_signed_receipt():
    numeric = _receipt()
    iso = _receipt(envelope=_envelope(deadline="2023-11-14T22:21:40Z"))
    assert iso["deadline"] == numeric["deadline"] == 1_700_000_500.0
    assert iso["sig"] == numeric["sig"]


def test_signing_does_not_mutate_envelope_and_payload_not_bound():
    env = _envelope()
    before = copy.deepcopy(env)
    receipt = br.sign_binding_receipt(
        task_id="T-bind", envelope=env, producer="a01-orchestrator",
        issued_at=_ISSUED_AT, key=_KEY,
    )
    assert env == before
    assert "payload" not in receipt


@pytest.mark.parametrize("field,value", [
    ("source", "evil-host"),
    ("operation", "lane.detach"),
    ("deadline", 1_700_000_999.0),
    ("producer", "mallory"),
    ("issued_at", _ISSUED_AT + 1),
    ("task_id", "T-other"),
])
def test_tampered_field_refused_typed(field, value):
    tampered = _receipt()
    tampered[field] = value
    assert br.verify_binding_receipt(tampered, key=_KEY) is False
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.require_verified_binding_receipt(tampered, key=_KEY)
    assert excinfo.value.code == ErrorCode.E_POLICY
    assert excinfo.value.reason == "tampered"
    # The refusal names the task carried by the receipt + the field.
    assert tampered["task_id"] in str(excinfo.value)
    assert _FIELD in str(excinfo.value)


def test_wrong_key_refused_tampered_no_key_probe():
    # Signature is checked before key_id, so a wrong key (and a forged
    # key_id) both collapse to tampered instead of probing the configured key.
    receipt = _receipt()
    assert br.verify_binding_receipt(receipt, key=_OTHER_KEY) is False
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.require_verified_binding_receipt(receipt, key=_OTHER_KEY)
    assert excinfo.value.code == ErrorCode.E_POLICY
    assert excinfo.value.reason == "tampered"

    forged = _receipt()
    forged["key_id"] = "0" * 16
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.require_verified_binding_receipt(forged, key=_KEY)
    assert excinfo.value.reason == "tampered"


def test_missing_signature_and_extra_field_refused():
    receipt = _receipt()
    del receipt["sig"]
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.require_verified_binding_receipt(receipt, key=_KEY)
    assert excinfo.value.reason == "missing-signature"

    extra = _receipt()
    extra["smuggled"] = "authority"
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.require_verified_binding_receipt(extra, key=_KEY)
    assert excinfo.value.reason == "tampered"


def test_missing_or_weak_key_fails_closed(monkeypatch):
    monkeypatch.delenv(br.BINDING_RECEIPT_KEY_ENV, raising=False)
    with pytest.raises(br.BindingReceiptError) as excinfo:
        _receipt(key=None)
    assert excinfo.value.code == ErrorCode.E_DEP
    assert excinfo.value.reason == "missing-key"

    receipt = _receipt()
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.verify_binding_receipt(receipt, key=None)
    assert excinfo.value.code == ErrorCode.E_DEP
    assert excinfo.value.reason == "missing-key"

    for weak in (b"short", b"changeme", b"test-signing-key"):
        with pytest.raises(br.BindingReceiptError) as excinfo:
            _receipt(key=weak)
        assert excinfo.value.code == ErrorCode.E_DEP
        assert excinfo.value.reason == "weak-key"


def test_env_key_is_the_dedicated_concept(monkeypatch):
    monkeypatch.setenv(br.BINDING_RECEIPT_KEY_ENV, _KEY.decode())
    receipt = br.sign_binding_receipt(
        task_id="T-bind", envelope=_envelope(), producer="a01-orchestrator",
        issued_at=_ISSUED_AT,
    )
    assert br.verify_binding_receipt(receipt) is True


def test_bad_inputs_refused_typed():
    with pytest.raises(br.BindingReceiptError) as excinfo:
        _receipt(task_id="  ")
    assert excinfo.value.code == ErrorCode.E_INPUT

    with pytest.raises(br.BindingReceiptError) as excinfo:
        _receipt(producer="")
    assert excinfo.value.code == ErrorCode.E_INPUT

    # Malformed U32 envelopes keep their E-CONTRACT taxonomy (U32 validator).
    with pytest.raises(SwarmError) as excinfo:
        _receipt(envelope={"source": "x"})
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_bind_then_read_verified_from_store(tmp_path):
    store = _store(tmp_path, notes={"keep": "me"})
    receipt = br.bind_task(
        store, "T-bind", _envelope(), "a01-orchestrator",
        key=_KEY, issued_at=_ISSUED_AT,
    )
    row = store.get("T-bind")
    # Additive only: pre-existing notes survive the provenance write.
    assert row["notes_json"]["keep"] == "me"
    assert row["notes_json"]["binding_receipt"] == receipt

    read_back = br.read_binding_receipt(store, "T-bind", key=_KEY)
    assert read_back == receipt


def test_tampered_stored_receipt_refused_on_read_path(tmp_path):
    store = _store(tmp_path)
    br.bind_task(
        store, "T-bind", _envelope(), "a01-orchestrator",
        key=_KEY, issued_at=_ISSUED_AT,
    )
    tampered = copy.deepcopy(store.get("T-bind")["notes_json"]["binding_receipt"])
    tampered["operation"] = "lane.detach"
    store.set_notes("T-bind", binding_receipt=tampered)

    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.read_binding_receipt(store, "T-bind", key=_KEY)
    assert excinfo.value.code == ErrorCode.E_POLICY
    assert excinfo.value.reason == "tampered"
    assert "T-bind" in str(excinfo.value)
    assert _FIELD in str(excinfo.value)


def test_wrong_key_refused_on_read_path(tmp_path):
    store = _store(tmp_path)
    br.bind_task(
        store, "T-bind", _envelope(), "a01-orchestrator",
        key=_KEY, issued_at=_ISSUED_AT,
    )
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.read_binding_receipt(store, "T-bind", key=_OTHER_KEY)
    assert excinfo.value.reason == "tampered"


def test_legacy_task_without_receipt_still_readable(tmp_path):
    store = _store(tmp_path)
    # Plain read path is untouched, and the receipt read returns None.
    assert store.get("T-bind")["notes_json"] == {}
    assert br.read_binding_receipt(store, "T-bind", key=_KEY) is None
    # ...but requiring a receipt refuses typed, naming task + field.
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.read_binding_receipt(store, "T-bind", key=_KEY, require=True)
    assert excinfo.value.code == ErrorCode.E_POLICY
    assert excinfo.value.reason == "missing-receipt"
    assert "T-bind" in str(excinfo.value)
    assert _FIELD in str(excinfo.value)


def test_receipt_bound_to_other_task_refused_on_read(tmp_path):
    store = _store(tmp_path)
    other = _receipt(task_id="T-other")
    store.set_notes("T-bind", binding_receipt=other)
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.read_binding_receipt(store, "T-bind", key=_KEY)
    assert excinfo.value.reason == "task-mismatch"


def test_whitespace_padded_key_is_the_stripped_key():
    padded = b"  " + _KEY + b" \t"
    assert br.binding_receipt_key_id(padded) == br.binding_receipt_key_id(_KEY)
    assert _receipt(key=padded) == _receipt()
    with pytest.raises(br.BindingReceiptError) as excinfo:
        _receipt(key=b"  test-signing-key  ")
    assert excinfo.value.reason == "weak-key"


def test_negative_and_far_future_epochs_refused():
    import hashlib
    import hmac
    for kwargs in ({"issued_at": -1.0}, {"envelope": _envelope(deadline=-1.0)}):
        with pytest.raises(br.BindingReceiptError) as excinfo:
            _receipt(**kwargs)
        assert excinfo.value.code == ErrorCode.E_INPUT
    for field, value in (("deadline", -1.0), ("issued_at", 1e308)):
        crafted = _receipt()
        crafted[field] = value
        crafted["sig"] = hmac.new(_KEY, br.canonical_receipt_bytes(crafted), hashlib.sha256).hexdigest()
        assert br.verify_binding_receipt(crafted, key=_KEY) is False


class _StubStore:
    def __init__(self, row, *, set_notes_impl=None):
        self._row, self._set = row, set_notes_impl
    def get(self, task_id):
        return self._row
    def set_notes(self, task_id, **kv):
        if self._set:
            self._set(self, task_id, kv)


@pytest.mark.parametrize("row", [None, {}, ["x"], {"notes_json": None},
                                  {"notes_json": "x"}, {"notes_json": {"binding_receipt": None}}])
def test_read_corrupt_notes_not_masked_as_legacy(row):
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.read_binding_receipt(_StubStore(row), "T-bind", key=_KEY)
    assert excinfo.value.reason in {"missing-task", "corrupt-notes"}
    assert br.read_binding_receipt(_StubStore({"notes_json": {}}), "T-bind", key=_KEY) is None


def test_bind_missing_task_and_store_failures_refused(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.bind_task(store, "T-missing", _envelope(), "a01-orchestrator", key=_KEY, issued_at=_ISSUED_AT)
    assert excinfo.value.reason == "missing-task"

    def _boom(_s, _t, _kv):
        raise RuntimeError("disk on fire")
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.bind_task(_StubStore({"notes_json": {}}, set_notes_impl=_boom),
                     "T-bind", _envelope(), "a01-orchestrator", key=_KEY, issued_at=_ISSUED_AT)
    assert excinfo.value.reason == "store-error"
    # A set_notes that silently stores nothing must not report success.
    with pytest.raises(br.BindingReceiptError) as excinfo:
        br.bind_task(_StubStore({"notes_json": {}}), "T-bind", _envelope(),
                     "a01-orchestrator", key=_KEY, issued_at=_ISSUED_AT)
    assert excinfo.value.reason == "read-back-mismatch"
