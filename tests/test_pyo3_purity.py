"""U21: PyO3 purity lint + panic-injection typed-exception tests.

Lint: ``scripts/_pyo3_purity_lint.py`` loaded by file path (handshake-test
convention). Panic injection: representative ``swarm._native`` entries are
called with invalid values; every case must raise a typed ``Exception``
(never PyO3 ``PanicException``, which is ``BaseException``-only) of the
entry's pinned family, with the pinned ``E-*`` prefix where the contract
requires one. The native module is loaded the way the U26 generator loads it
(direct extension-file load), so a stale local ``.so`` works; entries that
stale binary lacks are named and skipped explicitly.
"""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lint = _load_script("_pyo3_purity_lint", "scripts/_pyo3_purity_lint.py")
_gen = _load_script("_gen_native_stub_u21", "scripts/_gen_native_stub.py")


# --- lint -----------------------------------------------------------------

def test_lint_clean_on_real_tree() -> None:
    assert lint.lint_tree(ROOT) == []


def _fixture_tree(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "crates/gsd-python/src", tmp_path / "crates/gsd-python/src")
    (tmp_path / "swarm").mkdir()
    shutil.copy(ROOT / "swarm/_native.pyi", tmp_path / "swarm/_native.pyi")
    return tmp_path


def test_lint_fails_on_planted_panic_in_entry_wrapper(tmp_path: Path) -> None:
    tree = _fixture_tree(tmp_path)
    lib = tree / "crates/gsd-python/src/lib.rs"
    text = lib.read_text(encoding="utf-8")
    needle = "fn sched_normalize_claim(pattern: &str) -> PyResult<String> {"
    assert needle in text
    lib.write_text(
        text.replace(
            needle,
            needle + '\n    let _planted: Option<i32> = None; _planted.unwrap(); panic!("planted");',
            1,
        ),
        encoding="utf-8",
    )
    findings = lint.lint_tree(tree, runtime=False)
    panic_findings = [f for f in findings if "panic-surface" in f and "lib.rs" in f]
    assert len(panic_findings) == 2, findings  # unwrap() and panic!, each with file:line


def test_lint_fails_on_export_drift(tmp_path: Path) -> None:
    tree = _fixture_tree(tmp_path)
    stub = tree / "swarm/_native.pyi"
    text = stub.read_text(encoding="utf-8")
    assert '    "wire_codes",\n' in text
    stub.write_text(text.replace('    "wire_codes",\n', "", 1), encoding="utf-8")
    findings = lint.lint_tree(tree, runtime=False)
    assert any("export-drift" in f for f in findings), findings
    assert any("wire_codes" in f for f in findings), findings


def test_scan_ignores_test_only_panics_and_strings() -> None:
    text = (
        '#[cfg(test)]\nmod tests { fn t() { panic!("ok in tests"); } }\n'
        'fn entry() { let s = "panic! .unwrap()"; }\n'
    )
    assert lint.scan_panic_surface(Path("x.rs"), text) == []


# --- panic injection --------------------------------------------------------

def _native():
    module = _gen._load_runtime_module()
    if module is None:
        pytest.skip("no importable swarm._native extension in this environment")
    return module


# (label, call, exception type name, required message prefix or None)
INVALID_CASES = [
    ("code_from_wire unknown", lambda m: m.code_from_wire("bogus"), "ValueError", "unknown error code"),
    ("orch_status_invoke bad json", lambda m: m.orch_status_invoke(b"not json"), "ValueError", "E-INPUT:"),
    ("orch_status_invoke bad utf8", lambda m: m.orch_status_invoke(b"\xff"), "ValueError", "E-INPUT:"),
    ("decode_reply_wire missing keys", lambda m: m.decode_reply_wire(b"{}"), "ValueError", "E-CONTRACT:"),
    ("decode_reply_wire bad utf8", lambda m: m.decode_reply_wire(b"\xff"), "ValueError", "E-CONTRACT:"),
    ("redact_spans surrogate", lambda m: m.redact_spans("\ud800"), "UnicodeEncodeError", None),
    ("sched_order_ready surrogate", lambda m: m.sched_order_ready([("\ud800", 0, 0.0)]), "UnicodeEncodeError", None),
    ("sched_normalize_claim empty", lambda m: m.sched_normalize_claim(""), "ValueError", "E-INPUT:"),
    ("sched_normalize_claim absolute", lambda m: m.sched_normalize_claim("/etc/x"), "ValueError", "E-INPUT:"),
    ("sched_claims_overlap empty", lambda m: m.sched_claims_overlap("", "a"), "ValueError", "E-INPUT:"),
    ("sched_backoff_s negative base", lambda m: m.sched_backoff_s(1, -1.0, 10.0, 0.5, 0.0), "ValueError", "E-INPUT:"),
    ("sched_backoff_s jitter>1", lambda m: m.sched_backoff_s(1, 1.0, 10.0, 2.0, 0.0), "ValueError", "E-INPUT:"),
    ("sched_drain_plan NaN", lambda m: m.sched_drain_plan(float("nan"), 1.0, 1.0, 1.0, 1.0), "ValueError", "E-INPUT:"),
    ("ClaimTable.acquire empty pattern", lambda m: m.ClaimTable().acquire("A", [("", "exclusive")]), "ValueError", "E-INPUT:"),
    ("ClaimTable.acquire bad mode", lambda m: m.ClaimTable().acquire("A", [("a", "weird")]), "ValueError", "E-INPUT:"),
    ("AimdLimiter ctor min>max", lambda m: m.AimdLimiter(0, 5, 1.0, 1.0, 0), "ValueError", "E-INPUT:"),
    ("AimdLimiter.on_success NaN", lambda m: m.AimdLimiter(4, 1, 1.0, 10.0, 0).on_success(float("nan")), "ValueError", "E-INPUT:"),
    ("NativeCleanupFence.wait NaN", lambda m: m.NativeCleanupFence().wait(float("nan")), "ValueError", "E-INPUT:"),
    ("ChatPool zero workers", lambda m: m.ChatPool(m.Governor(), 0), "ValueError", "E-INPUT:"),
    ("ChatPool negative capacity", lambda m: m.ChatPool(m.Governor(), 1, -1), "OverflowError", None),
    ("graph_validate duplicate", lambda m: m.graph_validate(["a", "a"], []), "NativeInputError", "E-INPUT:"),
    ("graph_validate cycle", lambda m: m.graph_validate(["a", "b"], [("a", "b"), ("b", "a")]), "NativeContractError", "E-CONTRACT:"),
    ("graph_validate unknown edge node", lambda m: m.graph_validate(["a"], [("a", "b")]), "NativeInputError", "E-INPUT:"),
    ("graph_submit duplicate", lambda m: m.graph_submit(["a", "a"], []), "NativeInputError", "E-INPUT:"),
    ("registry_lookup empty", lambda m: m.registry_lookup(""), "NativeInputError", "E-INPUT:"),
    ("registry_lookup wrong type", lambda m: m.registry_lookup(1), "TypeError", "E-INPUT:"),
    ("error_from_py non-exception", lambda m: m.error_from_py(1), "NativeInputError", "E-INPUT:"),
    ("be_openapi_path_params bad template", lambda m: m.be_openapi_path_params("{"), "NativeInputError", "E-INPUT:"),
    ("be_route_collision bad entry shape", lambda m: m.be_route_collision([{"x": 1}]), "NativeInputError", "E-INPUT:"),
    ("be_route_collision non-dict entry", lambda m: m.be_route_collision([1]), "TypeError", "E-INPUT:"),
    ("be_route_norm wrong type", lambda m: m.be_route_norm(1), "TypeError", "E-INPUT:"),
    ("CircuitBreakerRegistry.snapshot wrong type", lambda m: m.CircuitBreakerRegistry().snapshot(1), "TypeError", None),
    ("Governor wrong arity", lambda m: m.Governor(1), "TypeError", None),
    ("run_scheduler missing ports", lambda m: m.run_scheduler(), "TypeError", None),
]


def _assert_typed(exc: BaseException, type_name: str, prefix: str | None, label: str) -> None:
    assert isinstance(exc, Exception), f"{label}: BaseException-only leak: {type(exc).__name__}"
    assert type(exc).__name__ != "PanicException", f"{label}: PanicException leak"
    assert type(exc).__name__ == type_name, f"{label}: expected {type_name}, got {type(exc).__name__}: {exc}"
    if prefix is not None:
        assert str(exc).startswith(prefix), f"{label}: message {exc!r} lacks prefix {prefix!r}"


def test_panic_injection_invalid_inputs_raise_typed_exceptions() -> None:
    module = _native()
    for label, call, type_name, prefix in INVALID_CASES:
        try:
            result = call(module)
        except BaseException as exc:  # noqa: BLE001 - the point is classifying every leak
            _assert_typed(exc, type_name, prefix, label)
        else:
            raise AssertionError(f"{label}: expected {type_name}, got result {result!r}")


def test_native_api_version_handshake_entry_if_present() -> None:
    module = _native()
    getter = getattr(module, "native_api_version", None)
    if getter is None:
        pytest.skip(
            "native_api_version absent from this (stale, pre-U26-rebuild) .so; "
            "present in crates/gsd-python/src/lib.rs, closed by the CI rebuild"
        )
    assert getter() == "native/1"
    try:
        getter(1)
    except BaseException as exc:  # noqa: BLE001
        _assert_typed(exc, "TypeError", None, "native_api_version wrong arity")
    else:
        raise AssertionError("native_api_version(1) must raise TypeError")
