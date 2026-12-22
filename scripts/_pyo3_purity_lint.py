#!/usr/bin/env python3
"""PyO3 purity lint for ``crates/gsd-python/src`` (U21, U19/U26-derived rules).

Stdlib-only, following ``scripts/_gen_native_stub.py`` conventions. Rules:

1. ``panic-surface`` — no ``panic!`` / ``.unwrap()`` / ``.expect(`` /
   ``unreachable!`` / ``todo!`` / ``unimplemented!`` / ``assert!`` in non-test
   Rust (comments and strings stripped; ``#[cfg(test)]`` items and ``#[test]``
   fns excluded). A reachable panic in a ``#[pyfunction]`` wrapper would cross
   the FFI as PyO3's ``PanicException`` (a ``BaseException``), contradicting the
   ``swarm/_native.pyi`` header claim (panic → ``E-INTERNAL``, typed exception).
2. ``export-drift`` — Rust registrations (``wrap_pyfunction!``,
   ``add_class::<…>`` via ``#[pyclass(name=…)]``, ``run_scheduler_function``)
   must match ``swarm/_native.pyi`` ``__all__``; the stub itself must still be
   what ``scripts/_gen_native_stub.py`` renders (reused ``check_stub`` /
   ``EXPORTED_NAMES``, not duplicated).
3. ``runtime-drift`` (real tree only) — built-extension ``dir()`` reconciled
   against the template via the generator's ``reconcile_runtime`` (which
   already explains a stale ``.so`` lacking ``native_api_version``).

Usage: python3 scripts/_pyo3_purity_lint.py [--root DIR] [--json]
Exit: 0 clean, 1 findings, 2 taxonomy (missing tree/stub).
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUST_SRC = Path("crates/gsd-python/src")
STUB_REL = Path("swarm/_native.pyi")

_PANIC_TOKENS = (
    re.compile(r"\bpanic!"),
    re.compile(r"\.unwrap\s*\(\s*\)"),
    re.compile(r"\.expect\s*\("),
    re.compile(r"\bunreachable!"),
    re.compile(r"\btodo!"),
    re.compile(r"\bunimplemented!"),
    re.compile(r"\bassert!"),
)


def _blank(text: str, keep_strings: bool) -> str:
    """Blank comments (and, unless keep_strings, strings/raw strings), preserving newlines/offsets."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        two = text[i : i + 2]
        if two == "//":
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif two == "/*":
            depth, j = 1, i + 2
            while j < n and depth:
                if text[j : j + 2] == "/*":
                    depth += 1
                    j += 2
                elif text[j : j + 2] == "*/":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            for k in range(i, min(j, n)):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif ch == '"' or (ch in "rbc" and _raw_string_start(text, i)):
            end = _string_end(text, i)
            if not keep_strings:
                for k in range(i, min(end, n)):
                    if out[k] != "\n":
                        out[k] = " "
            i = end
        else:
            i += 1
    return "".join(out)


def _raw_string_start(text: str, i: int) -> bool:
    if i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
        return False
    j = i + 1
    if text[j : j + 1] == "b":
        j += 1
    hashes = 0
    while text[j : j + 1] == "#":
        hashes += 1
        j += 1
    return hashes > 0 and text[j : j + 1] == '"' or (text[i + 1 : i + 2] == '"' and text[i] in "bc")


def _string_end(text: str, i: int) -> int:
    n = len(text)
    j = i
    if text[j] in "rbc":
        j += 1
        if text[j : j + 1] == "b":
            j += 1
    hashes = 0
    while text[j : j + 1] == "#":
        hashes += 1
        j += 1
    if text[j : j + 1] != '"':
        return i + 1
    j += 1
    if hashes:
        closer = '"' + "#" * hashes
        k = text.find(closer, j)
        return n if k < 0 else k + len(closer)
    while j < n:
        if text[j] == "\\":
            j += 2
        elif text[j] == '"':
            return j + 1
        else:
            j += 1
    return n


def _blank_test_items(text: str) -> str:
    """Blank ``#[cfg(test)]`` items and ``#[test]`` fns (brace/semicolon terminated)."""
    out = list(text)
    for marker in (r"#\[\s*cfg\s*\(\s*test\s*\)\s*\]", r"#\[\s*test\s*\]"):
        for m in re.finditer(marker, text):
            j = m.end()
            end = None
            while j < len(text):
                if text[j] == ";":
                    end = j + 1
                    break
                if text[j] == "{":
                    depth, k = 1, j + 1
                    while k < len(text) and depth:
                        depth += (text[k] == "{") - (text[k] == "}")
                        k += 1
                    end = k
                    break
                j += 1
            if end is not None:
                for k in range(m.start(), min(end, len(text))):
                    if out[k] != "\n":
                        out[k] = " "
    return "".join(out)


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def scan_panic_surface(rel: Path, text: str) -> list[str]:
    stripped = _blank_test_items(_blank(text, keep_strings=False))
    findings: list[str] = []
    for token in _PANIC_TOKENS:
        for m in token.finditer(stripped):
            findings.append(
                f"{rel}:{_line_of(stripped, m.start())}: panic-surface: "
                f"'{m.group(0).strip()}' reachable in non-test Rust "
                "(return a typed E-* error instead; a panic crosses the FFI as PanicException)"
            )
    return findings


def _load_generator():
    spec = importlib.util.spec_from_file_location("_gen_native_stub", ROOT / "scripts" / "_gen_native_stub.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load scripts/_gen_native_stub.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rust_export_registrations(root: Path) -> dict[str, tuple[Path, int]]:
    """Export name -> (file, line) for every registration under crates/gsd-python/src."""
    files = sorted((root / RUST_SRC).rglob("*.rs"))
    rename_fn: dict[str, str] = {}
    rename_class: dict[str, str] = {}
    texts: dict[Path, str] = {}
    for path in files:
        # Test-only registrations (embedded test modules in sched_run.rs) are not exports.
        text = _blank_test_items(_blank(path.read_text(encoding="utf-8"), keep_strings=True))
        texts[path] = text
        for m in re.finditer(r'#\[pyfunction\([^)]*name\s*=\s*"([^"]+)"[^]]*\)\][^#{}]*?\bfn\s+(\w+)', text, re.S):
            rename_fn[m.group(2)] = m.group(1)
        for m in re.finditer(r'#\[pyclass\([^)]*name\s*=\s*"([^"]+)"[^]]*\)\][^#{}]*?\bstruct\s+(\w+)', text, re.S):
            rename_class[m.group(2)] = m.group(1)
    exports: dict[str, tuple[Path, int]] = {}
    for path, text in texts.items():
        rel = path.relative_to(root)
        for m in re.finditer(r"wrap_pyfunction!\(\s*(\w+)", text):
            name = rename_fn.get(m.group(1), m.group(1))
            exports.setdefault(name, (rel, _line_of(text, m.start())))
        for m in re.finditer(r"add_class::<\s*(?:[\w:]+\s*::\s*)?(\w+)\s*>", text):
            name = rename_class.get(m.group(1), m.group(1))
            exports.setdefault(name, (rel, _line_of(text, m.start())))
        if "run_scheduler_function" in text and re.search(r'c"run_scheduler"|name\s*=\s*"run_scheduler"', text):
            m = re.search(r"run_scheduler_function\s*\(", text)
            if m:
                exports.setdefault("run_scheduler", (rel, _line_of(text, m.start())))
    return exports


def stub_all_names(stub_path: Path) -> tuple[list[str], int]:
    tree = ast.parse(stub_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            names = [str(e.value) for e in node.value.elts if isinstance(e, ast.Constant)]
            return names, node.lineno
    return [], 1


def lint_tree(root: Path, *, runtime: bool = True) -> list[str]:
    root = root.resolve()
    src_dir = root / RUST_SRC
    stub_path = root / STUB_REL
    if not src_dir.is_dir() or not stub_path.is_file():
        raise FileNotFoundError(f"expected {src_dir} and {stub_path} under {root}")
    findings: list[str] = []
    for path in sorted(src_dir.rglob("*.rs")):
        findings.extend(scan_panic_surface(path.relative_to(root), path.read_text(encoding="utf-8")))

    gen = _load_generator()
    for drift in gen.check_stub(stub_path):
        findings.append(f"{STUB_REL}:1: export-drift: {drift}")
    all_names, all_line = stub_all_names(stub_path)
    if frozenset(all_names) != frozenset(gen.EXPORTED_NAMES):
        findings.append(
            f"{STUB_REL}:{all_line}: export-drift: __all__ differs from generator "
            f"EXPORTED_NAMES (stub-only={sorted(set(all_names) - set(gen.EXPORTED_NAMES))}, "
            f"generator-only={sorted(set(gen.EXPORTED_NAMES) - set(all_names))})"
        )

    registered = rust_export_registrations(root)
    for name in sorted(set(registered) - set(all_names)):
        rel, line = registered[name]
        findings.append(f"{rel}:{line}: export-drift: '{name}' is registered in Rust but absent from {STUB_REL} __all__")
    for name in sorted(set(all_names) - set(registered)):
        findings.append(f"{STUB_REL}:{all_line}: export-drift: '{name}' is in __all__ but never registered in Rust")

    if runtime and root == ROOT:
        runtime_names = gen.probe_runtime_names()
        if runtime_names is not None:
            for name in gen.reconcile_runtime(runtime_names):
                findings.append(f"{STUB_REL}:{all_line}: runtime-drift: '{name}' differs between stub template and built extension dir()")
    return sorted(set(findings))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="tree to lint (default: repository root)")
    parser.add_argument("--json", action="store_true", help="print findings as JSON")
    parser.add_argument("--no-runtime", action="store_true", help="skip built-extension reconciliation")
    args = parser.parse_args(argv)
    try:
        findings = lint_tree(args.root, runtime=not args.no_runtime)
    except (FileNotFoundError, OSError) as exc:
        print(f"pyo3-purity-lint: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"status": "fail" if findings else "ok", "findings": findings}, sort_keys=True))
    elif findings:
        for finding in findings:
            print(finding)
        print(f"pyo3-purity-lint: {len(findings)} finding(s)", file=sys.stderr)
    else:
        print("pyo3-purity-lint: clean (panic-surface, export-drift, runtime-drift)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
