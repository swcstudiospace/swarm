"""U5: Loop Contract registry transport (D1) — file default parity,
fixture transport, deferred E-DEP, tampered-doc rejection."""
from __future__ import annotations

import copy

import pytest

from swarm import loop_contract
from swarm.errors import ErrorCode, SwarmError


class FixtureTransport:
    """Serves a fixed generated doc for the known pair; typed-loud otherwise."""

    def __init__(self, doc):
        self._doc = doc

    def fetch(self, name, version):
        if (name, version) != (loop_contract.CONTRACT_NAME, loop_contract.CONTRACT_VERSION):
            raise SwarmError(ErrorCode.E_INPUT, f"fixture: unknown registry {(name, version)!r}")
        return copy.deepcopy(self._doc)


def test_default_load_is_the_file_doc(monkeypatch):
    monkeypatch.delenv(loop_contract.REGISTRY_TRANSPORT_ENV, raising=False)
    doc = loop_contract.load_registry()
    assert doc == loop_contract.build_registry()
    assert doc["digest"] == loop_contract.load_registry(
        transport=loop_contract.FileTransport())["digest"]


def test_fixture_transport_matches_file_path():
    generated = loop_contract.build_registry()
    via_fixture = loop_contract.load_registry(transport=FixtureTransport(generated))
    via_file = loop_contract.load_registry()
    assert via_fixture == via_file
    assert via_fixture["digest"] == via_file["digest"]


def test_unknown_name_or_version_is_typed_loud():
    generated = loop_contract.build_registry()
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry(name="nope", transport=FixtureTransport(generated))
    assert exc.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry(version="99", transport=FixtureTransport(generated))
    assert exc.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry(name="nope")
    assert exc.value.code is ErrorCode.E_INPUT


def test_deferred_transport_raises_e_dep_naming_d1_d10_and_fallback():
    with pytest.raises(loop_contract.RegistryTransportDeferredError) as exc:
        loop_contract.load_registry(transport=loop_contract.DeferredTransport())
    assert exc.value.code is ErrorCode.E_DEP
    msg = str(exc.value)
    assert "D1" in msg and "D10" in msg and "file" in msg


def test_env_selection(monkeypatch):
    generated = loop_contract.build_registry()
    monkeypatch.setenv(loop_contract.REGISTRY_TRANSPORT_ENV, "file")
    assert loop_contract.load_registry()["digest"] == generated["digest"]
    monkeypatch.setenv(loop_contract.REGISTRY_TRANSPORT_ENV, "deferred")
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry()
    assert exc.value.code is ErrorCode.E_DEP
    monkeypatch.setenv(loop_contract.REGISTRY_TRANSPORT_ENV, "bogus")
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry()
    assert exc.value.code is ErrorCode.E_INPUT
    # Explicit transport overrides the env pin.
    monkeypatch.setenv(loop_contract.REGISTRY_TRANSPORT_ENV, "deferred")
    assert loop_contract.load_registry(
        transport=FixtureTransport(generated))["digest"] == generated["digest"]


def test_tampered_fixture_doc_rejected():
    tampered = loop_contract.build_registry()
    first = sorted(tampered["tables"])[0]
    tampered["tables"][first]["states"] = list(tampered["tables"][first]["states"]) + ["BOGUS"]
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry(transport=FixtureTransport(tampered))
    assert exc.value.code is ErrorCode.E_CONTRACT
    # The same doc is rejected by validate_registry directly.
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(tampered)


def test_fetched_digest_drift_rejected():
    drifted = loop_contract.build_registry()
    drifted["digest"] = "0" * 64
    with pytest.raises(SwarmError) as exc:
        loop_contract.load_registry(transport=FixtureTransport(drifted))
    assert exc.value.code is ErrorCode.E_CONTRACT
    assert "digest" in str(exc.value)
