"""U26: generated ``swarm/_native.pyi`` drift check + native version handshake.

The generator (``scripts/_gen_native_stub.py``, loaded by file path like other
``scripts/_*.py`` tools) is the stub's source of truth: ``--check`` drift is the
rendered template vs ``swarm/_native.pyi`` on disk. The handshake lives in
``swarm._native_loader.check_native_version`` and is exercised with fake modules,
so these tests need no compiled extension.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
GEN_PATH = ROOT / "scripts" / "_gen_native_stub.py"
STUB_PATH = ROOT / "swarm" / "_native.pyi"


def _load_generator():
    spec = importlib.util.spec_from_file_location("_gen_native_stub", GEN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generator_renders_the_stub_on_disk() -> None:
    gen = _load_generator()
    assert gen.check_stub(STUB_PATH) == []


def test_drift_check_fails_on_a_tampered_copy(tmp_path: Path) -> None:
    gen = _load_generator()
    tampered = tmp_path / "_native.pyi"
    tampered.write_text(STUB_PATH.read_text(encoding="utf-8") + "\ndef tampered() -> None: ...\n", encoding="utf-8")
    drift = gen.check_stub(tampered)
    assert drift, "tampered stub must report drift"
    assert tampered.read_text(encoding="utf-8").endswith("def tampered() -> None: ...\n")


def test_render_is_byte_identical_across_runs() -> None:
    gen = _load_generator()
    assert gen.render_stub() == gen.render_stub()


def test_runtime_reconciliation_has_no_unexplained_delta() -> None:
    gen = _load_generator()
    runtime = gen.probe_runtime_names()
    if runtime is None:
        pytest.skip("no importable swarm._native extension in this environment")
    assert gen.reconcile_runtime(runtime) == []


def test_handshake_passes_on_the_expected_version() -> None:
    from swarm._native_loader import NATIVE_API_VERSION, check_native_version

    module = SimpleNamespace(native_api_version=lambda: NATIVE_API_VERSION)
    assert check_native_version(module) == NATIVE_API_VERSION


def test_handshake_refuses_a_wrong_version_loudly() -> None:
    from swarm._native_loader import NATIVE_API_VERSION, NativeVersionMismatchError, check_native_version

    module = SimpleNamespace(native_api_version=lambda: "native/999")
    with pytest.raises(NativeVersionMismatchError) as caught:
        check_native_version(module)
    assert caught.value.expected == NATIVE_API_VERSION
    assert caught.value.actual == "native/999"
    assert NATIVE_API_VERSION in str(caught.value)
    assert "native/999" in str(caught.value)


def test_handshake_refuses_a_missing_getter_loudly() -> None:
    from swarm._native_loader import NATIVE_API_VERSION, NativeVersionMismatchError, check_native_version

    with pytest.raises(NativeVersionMismatchError) as caught:
        check_native_version(SimpleNamespace())
    assert caught.value.expected == NATIVE_API_VERSION
    assert caught.value.actual is None
    assert NATIVE_API_VERSION in str(caught.value)


def test_load_native_checks_the_handshake_after_import(monkeypatch: pytest.MonkeyPatch) -> None:
    import swarm._native_loader as loader

    good = SimpleNamespace(native_api_version=lambda: loader.NATIVE_API_VERSION)
    monkeypatch.setattr(loader.importlib, "import_module", lambda _name: good)
    assert loader.load_native() is good

    bad = SimpleNamespace(native_api_version=lambda: "native/0")
    monkeypatch.setattr(loader.importlib, "import_module", lambda _name: bad)
    with pytest.raises(loader.NativeVersionMismatchError):
        loader.load_native()


def test_handshake_wraps_exceptions_and_propagates_base_exceptions() -> None:
    from swarm._native_loader import NativeVersionMismatchError, check_native_version

    class Exploding:
        def __getattr__(self, name: str) -> object:
            raise RuntimeError("boom")

    with pytest.raises(NativeVersionMismatchError):
        check_native_version(Exploding())  # type: ignore[arg-type]

    def raise_runtime() -> str:
        raise RuntimeError("boom")

    with pytest.raises(NativeVersionMismatchError):
        check_native_version(SimpleNamespace(native_api_version=raise_runtime))

    def raise_interrupt() -> str:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        check_native_version(SimpleNamespace(native_api_version=raise_interrupt))


def test_load_native_legacy_missing_getter_warns_and_returns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import swarm._native_loader as loader

    legacy = SimpleNamespace()
    monkeypatch.setattr(loader.importlib, "import_module", lambda _name: legacy)
    with caplog.at_level(logging.WARNING, logger="swarm._native_loader"):
        assert loader.load_native() is legacy
    assert "native_api_version" in caplog.text


def test_rust_registration_requires_add_function_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gen = _load_generator()
    lib_rs = tmp_path / "lib.rs"
    monkeypatch.setattr(gen, "NATIVE_LIB_RS", lib_rs)
    lib_rs.write_text("// native_api_version mentioned in a comment\nconst X: &str = \"native_api_version\";\n", encoding="utf-8")
    assert gen._rust_registers_native_api_version() is False
    lib_rs.write_text("// m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n", encoding="utf-8")
    assert gen._rust_registers_native_api_version() is False
    lib_rs.write_text("/* m.add_function(wrap_pyfunction!(native_api_version, m)?)?; */\n", encoding="utf-8")
    assert gen._rust_registers_native_api_version() is False
    lib_rs.write_text('const X: &str = "m.add_function(wrap_pyfunction!(native_api_version, m)?)?;";\n', encoding="utf-8")
    assert gen._rust_registers_native_api_version() is False
    lib_rs.write_text("m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n", encoding="utf-8")
    assert gen._rust_registers_native_api_version() is True


def test_main_check_succeeds_without_runtime_but_regenerate_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    gen = _load_generator()
    monkeypatch.setattr(gen, "probe_runtime_names", lambda: None)
    assert gen.main([]) == 0
    assert gen.main(["--check"]) == 0
    # Unexplained runtime delta alone also does not fail --check (stub drift only).
    monkeypatch.setattr(gen, "probe_runtime_names", lambda: frozenset({"bogus_export"}))
    assert gen.main(["--check"]) == 0


def test_load_runtime_module_prefers_normal_import(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    gen = _load_generator()
    sentinel = SimpleNamespace()
    monkeypatch.setattr(gen, "STUB_PATH", tmp_path / "_native.pyi")
    (tmp_path / "_native.bogus.so").write_bytes(b"not a real extension")
    monkeypatch.setattr(gen.importlib, "import_module", lambda _name: sentinel)
    assert gen._load_runtime_module() is sentinel
