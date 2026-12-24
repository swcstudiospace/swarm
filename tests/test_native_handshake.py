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


def test_handshake_propagates_getter_exceptions_unchanged() -> None:
    # F-11: a native bug in native_api_version() is not a version mismatch;
    # wrapping it as NativeVersionMismatchError (an ImportError) would let
    # `except ImportError` fallbacks silently downgrade it to pure Python.
    from swarm._native_loader import check_native_version

    class Exploding:
        def __getattr__(self, name: str) -> object:
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        check_native_version(Exploding())  # type: ignore[arg-type]

    def raise_runtime() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        check_native_version(SimpleNamespace(native_api_version=raise_runtime))

    def raise_type() -> str:
        raise TypeError("bad type")

    with pytest.raises(TypeError, match="bad type"):
        check_native_version(SimpleNamespace(native_api_version=raise_type))

    def raise_interrupt() -> str:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        check_native_version(SimpleNamespace(native_api_version=raise_interrupt))


def test_load_native_legacy_missing_getter_is_refused_loudly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import swarm._native_loader as loader

    # F-4: no legacy bypass for direct callers, but the error IS an
    # ImportError (and RuntimeError), so existing `except ImportError`
    # pure-Python fallbacks degrade on a stale/pre-handshake binary
    # instead of propagating a RuntimeError.
    assert issubclass(loader.NativeVersionMismatchError, ImportError)
    assert issubclass(loader.NativeVersionMismatchError, RuntimeError)
    legacy = SimpleNamespace()
    monkeypatch.setattr(loader.importlib, "import_module", lambda _name: legacy)
    with pytest.raises(loader.NativeVersionMismatchError) as caught:
        loader.load_native()
    assert caught.value.actual is None
    assert loader.NATIVE_API_VERSION in str(caught.value)
    with pytest.raises(ImportError):
        loader.load_native()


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
    assert gen._rust_registers_native_api_version() is False  # not inside fn _native
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    if false { m.add_function(wrap_pyfunction!(native_api_version, m)?)?; }\n    Ok(())\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # dead nested block
    lib_rs.write_text(
        "fn unreachable_fn() { m.add_function(wrap_pyfunction!(native_api_version, m)?)?; }\n"
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> { Ok(()) }\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # wrong/unreachable fn
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    return Ok(());\n    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # after unconditional return
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    #[cfg(false)]\n    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n    Ok(())\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # cfg-disabled
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    #[cfg(false)]\n\n    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n    Ok(())\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # cfg-disabled, blank-line gap
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    if cfg!(unix) { return Ok(()); }\n    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n    Ok(())\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # conditional return guard
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    let _x = if false { 1 } else { 2 };\n    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n    Ok(())\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is True  # branch does not guard registration
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n    Ok(())\n}\n"
        "#[cfg(false)]\nfn _native(m: &Bound<'_, PyModule>) -> PyResult<()> { Ok(()) }\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is False  # duplicate _native definition: fail closed
    lib_rs.write_text(
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    m.add_function(wrap_pyfunction!(native_api_version, m)?)?;\n    Ok(())\n}\n",
        encoding="utf-8",
    )
    assert gen._rust_registers_native_api_version() is True


def test_main_check_succeeds_without_runtime_but_regenerate_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gen = _load_generator()
    stub_path = tmp_path / "_native.pyi"
    stub_path.write_text(gen.render_stub(), encoding="utf-8")
    monkeypatch.setattr(gen, "STUB_PATH", stub_path)
    monkeypatch.setattr(gen, "probe_runtime_names", lambda: None)
    assert gen.main([]) == 0
    assert gen.main(["--check"]) == 0
    # F-4: an unexplained runtime delta fails --check (exit 1); plain
    # regeneration stays warn-only and still succeeds.
    monkeypatch.setattr(gen, "probe_runtime_names", lambda: frozenset({"bogus_export"}))
    assert gen.main(["--check"]) == 1
    assert gen.main([]) == 0


def test_load_runtime_module_prefers_normal_import(monkeypatch: pytest.MonkeyPatch) -> None:
    # F-16: _load_runtime_module uses only importlib.import_module("swarm._native");
    # it never reads STUB_PATH or execs a .so beside the stub. Pin the exact
    # normal-import call so a regression to stub-relative loading fails here.
    gen = _load_generator()
    sentinel = SimpleNamespace()
    calls: list[str] = []

    def _import(name: str) -> SimpleNamespace:
        calls.append(name)
        return sentinel

    monkeypatch.setattr(gen.importlib, "import_module", _import)
    assert gen._load_runtime_module() is sentinel
    assert calls == ["swarm._native"]


def test_load_runtime_module_returns_none_only_when_genuinely_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen = _load_generator()

    def _absent(_name: str) -> None:
        raise ModuleNotFoundError("No module named 'swarm._native'", name="swarm._native")

    monkeypatch.setattr(gen.importlib, "import_module", _absent)
    assert gen._load_runtime_module() is None


def test_load_runtime_module_propagates_broken_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    # F-12: a broken (not absent) extension must fail closed, not look absent.
    gen = _load_generator()

    def _runtime_fail(_name: str) -> None:
        raise RuntimeError("init boom")

    monkeypatch.setattr(gen.importlib, "import_module", _runtime_fail)
    with pytest.raises(RuntimeError, match="init boom"):
        gen._load_runtime_module()

    def _symbol_fail(_name: str) -> None:
        raise ImportError("undefined symbol: PyInit__native")

    monkeypatch.setattr(gen.importlib, "import_module", _symbol_fail)
    with pytest.raises(ImportError, match="undefined symbol"):
        gen._load_runtime_module()


def test_handshake_rejects_non_str_and_str_subclass_versions() -> None:
    # F-17: exact-type gate -- an object whose __eq__ accepts the version,
    # raw bytes, and a str subclass must all fail the handshake.
    from swarm._native_loader import NativeVersionMismatchError, check_native_version

    class Evil:
        def __eq__(self, other: object) -> bool:
            return True

    class SubStr(str):
        pass

    for actual in (Evil(), b"native/1", SubStr("native/1"), 1):
        with pytest.raises(NativeVersionMismatchError):
            check_native_version(SimpleNamespace(native_api_version=lambda a=actual: a))  # type: ignore[arg-type]


def test_load_runtime_module_only_none_on_exact_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    # F-18: hint-prefixed wrappers and version mismatches propagate; only the
    # loader's exact missing-module hint returns None.
    import swarm._native_loader as loader

    gen = _load_generator()

    def _exact_hint(_name: str) -> None:
        raise ImportError(loader._INSTALL_HINT)

    monkeypatch.setattr(gen.importlib, "import_module", _exact_hint)
    assert gen._load_runtime_module() is None

    def _wrapped_hint(_name: str) -> None:
        raise ImportError(f"{loader._INSTALL_HINT} Import failed with: boom")

    monkeypatch.setattr(gen.importlib, "import_module", _wrapped_hint)
    with pytest.raises(ImportError, match="Import failed with"):
        gen._load_runtime_module()

    def _mismatch(_name: str) -> None:
        raise loader.NativeVersionMismatchError(loader.NATIVE_API_VERSION, "native/0")

    monkeypatch.setattr(gen.importlib, "import_module", _mismatch)
    with pytest.raises(loader.NativeVersionMismatchError):
        gen._load_runtime_module()


def test_rust_registration_fail_closed_on_diverging_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # F-19: diverging prefix statements (anywhere) reject; generic ? and
    # closure returns do not.
    gen = _load_generator()
    lib_rs = tmp_path / "lib.rs"
    monkeypatch.setattr(gen, "NATIVE_LIB_RS", lib_rs)
    reg = "m.add_function(wrap_pyfunction!(native_api_version, m)?)?;"
    head = "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
    for prefix in (
        'Err::<(), _>("boom")?;\n',
        "std::process::exit(1);\n",
        "match x { _ => return Ok(()) };\n",
        "foo!{ return Ok(()); }\n",
        "let _x = { 1 };\n{ return Ok(()); }\n",
    ):
        lib_rs.write_text(head + "    " + prefix + "    " + reg + "\n    Ok(())\n}\n", encoding="utf-8")
        assert gen._rust_registers_native_api_version() is False, prefix
    for prefix in ("let _x = foo()?;\n", "let _f = || { return 1; };\n"):
        lib_rs.write_text(head + "    " + prefix + "    " + reg + "\n    Ok(())\n}\n", encoding="utf-8")
        assert gen._rust_registers_native_api_version() is True, prefix


def test_strip_rust_raw_boundary_and_long_char_escape() -> None:
    # F-21: identifier-tail r is not a raw prefix; a long \u{...} char literal
    # blanks deterministically without hiding the live registration.
    gen = _load_generator()
    stripped = gen._strip_rust_comments_and_strings(
        'let x = bar"a\\" m.add_function(fake)";\n'
        "let c = '\\u{10FFFF}';\n"
        'let s = r#"m.add_function(fake)"#;\n'
        "fn f<'a>(x: &'a str) { m.add_function(real); }\n"
    )
    assert "fake" not in stripped
    assert "10FFFF" not in stripped
    assert "<'a>" in stripped
    assert "m.add_function(real)" in stripped
