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
from collections import deque
from collections.abc import Iterator
from itertools import accumulate, starmap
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


def _blank_span(out: list[str], start: int, end: int) -> None:
    """Replace out[start:end] with spaces, keeping newlines so offsets and line numbers hold."""
    out[start:end] = ["\n" if c == "\n" else " " for c in out[start:end]]


# every position where a comment or a string may open; only one character is consumed, so no opener hides another
_OPENERS = re.compile(r'/(?=[/*])|["rbc]')
_COMMENT_MARKS = re.compile(r"/\*|\*/")


def _balanced_end(marks: re.Pattern[str], opener: str, text: str, start: int) -> int:
    """End of the mark closing the `opener` found at `start`, or the end of `text` when unterminated."""
    depths = accumulate(
        marks.finditer(text, start),
        lambda state, mark: (state[0] + (1 if mark.group() == opener else -1), mark.end()),
        initial=(0, start),
    )
    next(depths)  # the initial state precedes the opener
    return next((end for depth, end in depths if depth == 0), len(text))


def _blank(text: str, keep_strings: bool) -> str:
    """Blank comments (and, unless keep_strings, strings/raw strings), preserving newlines/offsets."""
    out = list(text)
    resume = 0  # openers before this offset are inside the previous comment or string

    def blank_token(opener: re.Match[str]) -> None:
        nonlocal resume
        i = opener.start()
        mark = text[i : i + 2] if opener.group() == "/" else opener.group()
        if i < resume:
            return
        if mark == "//":
            newline = text.find("\n", i)
            resume = len(text) if newline < 0 else newline
        elif mark == "/*":
            resume = _balanced_end(_COMMENT_MARKS, "/*", text, i)
        elif mark == '"' or _raw_string_start(text, i):
            resume = _string_end(text, i)
            if keep_strings:
                return
        else:
            return
        _blank_span(out, i, min(resume, len(text)))

    deque(map(blank_token, _OPENERS.finditer(text)), maxlen=0)
    return "".join(out)


_HASHES = re.compile(r"#*")
# the body of a quoted string after its opening quote, escapes included, up to and with the closing quote
_STRING_BODY = re.compile(r'[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)


def _raw_string_start(text: str, i: int) -> bool:
    if i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
        return False
    j = i + 1
    if text[j : j + 1] == "b":
        j += 1
    end = _HASHES.match(text, j).end()  # type: ignore[union-attr]  # `#*` always matches
    return end > j and text[end : end + 1] == '"' or (text[i + 1 : i + 2] == '"' and text[i] in "bc")


def _string_end(text: str, i: int) -> int:
    j = i
    if text[j] in "rbc":
        j += 1
        if text[j : j + 1] == "b":
            j += 1
    end = _HASHES.match(text, j).end()  # type: ignore[union-attr]  # `#*` always matches
    hashes = end - j
    j = end
    if text[j : j + 1] != '"':
        return i + 1
    j += 1
    if hashes:
        closer = '"' + "#" * hashes
        k = text.find(closer, j)
        return len(text) if k < 0 else k + len(closer)
    body = _STRING_BODY.match(text, j)
    return body.end() if body else len(text)


_ITEM_OPEN = re.compile(r"[;{]")
_BRACES = re.compile(r"[{}]")
_TEST_MARKERS = (
    re.compile(r"#\[\s*cfg\s*\(\s*test\s*\)\s*\]"),
    re.compile(r"#\[\s*test\s*\]"),
)


def _item_end(text: str, start: int) -> int | None:
    """End of the item starting at `start`: after its `;` or the brace closing its body; None when neither follows."""
    opener = _ITEM_OPEN.search(text, start)
    if opener is None:
        return None
    if opener.group() == ";":
        return opener.end()
    return _balanced_end(_BRACES, "{", text, opener.start())


def _blank_test_items(text: str) -> str:
    """Blank ``#[cfg(test)]`` items and ``#[test]`` fns (brace/semicolon terminated)."""
    out = list(text)
    spans = ((m.start(), _item_end(text, m.end())) for marker in _TEST_MARKERS for m in marker.finditer(text))
    deque((_blank_span(out, start, end) for start, end in spans if end is not None), maxlen=0)
    return "".join(out)


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def scan_panic_surface(rel: Path, text: str) -> list[str]:
    stripped = _blank_test_items(_blank(text, keep_strings=False))
    return [
        f"{rel}:{_line_of(stripped, m.start())}: panic-surface: "
        f"'{m.group(0).strip()}' reachable in non-test Rust "
        "(return a typed E-* error instead; a panic crosses the FFI as PanicException)"
        for token in _PANIC_TOKENS
        for m in token.finditer(stripped)
    ]


def _load_generator():
    spec = importlib.util.spec_from_file_location("_gen_native_stub", ROOT / "scripts" / "_gen_native_stub.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load scripts/_gen_native_stub.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_RENAMED_FN = re.compile(r'#\[pyfunction\([^)]*name\s*=\s*"([^"]+)"[^]]*\)\][^#{}]*?\bfn\s+(\w+)', re.S)
_RENAMED_CLASS = re.compile(r'#\[pyclass\([^)]*name\s*=\s*"([^"]+)"[^]]*\)\][^#{}]*?\bstruct\s+(\w+)', re.S)
_WRAPPED_FN = re.compile(r"wrap_pyfunction!\(\s*(\w+)")
_ADDED_CLASS = re.compile(r"add_class::<\s*(?:[\w:]+\s*::\s*)?(\w+)\s*>")


def _renames(pattern: re.Pattern[str], texts: dict[Path, str]) -> dict[str, str]:
    """Rust identifier -> exported name for every ``name = "…"`` attribute matched by `pattern`."""
    return {m.group(2): m.group(1) for text in texts.values() for m in pattern.finditer(text)}


def _registrations(text: str, rename_fn: dict[str, str], rename_class: dict[str, str]) -> Iterator[tuple[str, int]]:
    """(export name, offset) for every registration in one source file."""
    yield from ((rename_fn.get(m.group(1), m.group(1)), m.start()) for m in _WRAPPED_FN.finditer(text))
    yield from ((rename_class.get(m.group(1), m.group(1)), m.start()) for m in _ADDED_CLASS.finditer(text))
    if "run_scheduler_function" in text and re.search(r'c"run_scheduler"|name\s*=\s*"run_scheduler"', text):
        call = re.search(r"run_scheduler_function\s*\(", text)
        if call:
            yield "run_scheduler", call.start()


def rust_export_registrations(root: Path) -> dict[str, tuple[Path, int]]:
    """Export name -> (file, line) for every registration under crates/gsd-python/src."""
    # Test-only registrations (embedded test modules in sched_run.rs) are not exports.
    texts = {
        path: _blank_test_items(_blank(path.read_text(encoding="utf-8"), keep_strings=True))
        for path in sorted((root / RUST_SRC).rglob("*.rs"))
    }
    rename_fn = _renames(_RENAMED_FN, texts)
    rename_class = _renames(_RENAMED_CLASS, texts)
    exports: dict[str, tuple[Path, int]] = {}
    found = (
        (name, (rel, _line_of(text, offset)))
        for path, text in texts.items()
        for rel in (path.relative_to(root),)
        for name, offset in _registrations(text, rename_fn, rename_class)
    )
    deque(starmap(exports.setdefault, found), maxlen=0)  # first registration wins
    return exports


def stub_all_names(stub_path: Path) -> tuple[list[str], int]:
    tree = ast.parse(stub_path.read_text(encoding="utf-8"))
    return next(
        (
            ([str(e.value) for e in node.value.elts if isinstance(e, ast.Constant)], node.lineno)
            for node in tree.body
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
        ),
        ([], 1),
    )


def lint_tree(root: Path, *, runtime: bool = True) -> list[str]:
    root = root.resolve()
    src_dir = root / RUST_SRC
    stub_path = root / STUB_REL
    if not src_dir.is_dir() or not stub_path.is_file():
        raise FileNotFoundError(f"expected {src_dir} and {stub_path} under {root}")
    findings = [
        finding
        for path in sorted(src_dir.rglob("*.rs"))
        for finding in scan_panic_surface(path.relative_to(root), path.read_text(encoding="utf-8"))
    ]

    gen = _load_generator()
    findings.extend(f"{STUB_REL}:1: export-drift: {drift}" for drift in gen.check_stub(stub_path))
    all_names, all_line = stub_all_names(stub_path)
    if frozenset(all_names) != frozenset(gen.EXPORTED_NAMES):
        findings.append(
            f"{STUB_REL}:{all_line}: export-drift: __all__ differs from generator "
            f"EXPORTED_NAMES (stub-only={sorted(set(all_names) - set(gen.EXPORTED_NAMES))}, "
            f"generator-only={sorted(set(gen.EXPORTED_NAMES) - set(all_names))})"
        )

    registered = rust_export_registrations(root)

    findings.extend(
        f"{rel}:{line}: export-drift: '{name}' is registered in Rust but absent from {STUB_REL} __all__"
        for name in sorted(set(registered) - set(all_names))
        for rel, line in (registered[name],)
    )
    findings.extend(
        f"{STUB_REL}:{all_line}: export-drift: '{name}' is in __all__ but never registered in Rust"
        for name in sorted(set(all_names) - set(registered))
    )

    if runtime and root == ROOT:
        runtime_names = gen.probe_runtime_names()
        if runtime_names is not None:
            findings.extend(
                f"{STUB_REL}:{all_line}: runtime-drift: '{name}' differs between stub template and built extension dir()"
                for name in gen.reconcile_runtime(runtime_names)
            )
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
        print("\n".join(findings))
        print(f"pyo3-purity-lint: {len(findings)} finding(s)", file=sys.stderr)
    else:
        print("pyo3-purity-lint: clean (panic-surface, export-drift, runtime-drift)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
