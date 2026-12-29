"""The loop gate: what counts as a loop statement in each language, and that any one of them fails."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "_check_no_loops.py"
sys.path.insert(0, str(ROOT / "scripts"))

import _check_no_loops as gate  # noqa: E402


def lines(found: list[tuple[int, str]]) -> list[tuple[int, str]]:
    return sorted(found)


def test_python_counts_statements_not_comprehensions() -> None:
    text = "xs = [y for y in range(3)]\nfor x in xs:\n    pass\nasync def f():\n    async for x in g():\n        while x:\n            pass\n"
    assert gate.python_loops(text) == [(2, "for"), (5, "async for"), (6, "while")]


@pytest.mark.parametrize(
    "text",
    [
        "const s = 'for (;;)'; // while (true)\n/* do { } while (x) */\n",
        "const t = `for (const x of y) ${a + 1}`;\n",
        "const r = /while\\(x\\)/.test(s); const q = a / b / c;\n",
        "map.for(x); Symbol.for('k'); const o = { while: 1, for: 2 };\n",
        "items.forEach((x) => x);\n",
    ],
)
def test_script_ignores_text_that_is_not_a_loop(text: str) -> None:
    assert gate.script_loops(text) == []


def test_script_counts_loops_including_template_code() -> None:
    text = (
        "for (const x of y) {}\n"
        "const s = `a ${(() => { while (n) n--; return `${m}`; })()} b`;\n"
        "async function f() { for await (const c of s) {} }\n"
        "do { i++ } while (i < 2);\n"
        "const half = total / 2; for (;;) break;\n"
    )
    assert lines(gate.script_loops(text)) == [
        (1, "for"),
        (2, "while"),
        (3, "for await"),
        (4, "do"),
        (4, "while"),
        (5, "for"),
    ]


def test_rust_skips_impls_literals_lifetimes_and_tests() -> None:
    text = """
impl<'a> Display for Row<'a> where Row<'a>: Sized {
    fn f(&self, g: &dyn for<'b> Fn(&'b u8)) -> char {
        let s = "for x in y { loop {} }"; /* while /* nested */ loop {} */
        let raw = r#"while true"#;
        for Point { x, .. } in points { }
        'outer: while x > 0 { break 'outer; }
        loop { return '{'; }
    }
}
#[test]
fn counted_elsewhere() { for x in y {} }
#[cfg(test)]
mod tests {
    fn t() { loop {} }
}
pub(in crate::a) fn g() {}
"""
    assert [kind for _, kind in gate.rust_loops(text)] == ["for", "while", "loop"]


def test_rust_counts_unspaced_in_and_loops_after_an_impl_header() -> None:
    text = """
impl Marker for Row {}
fn f(v: V) {
    for x in v { g(x); }
    while x > 0 {}
    for i in(0..3) {}
    for (a, b)in v {}
    for(a, b) in&v {}
}
"""
    assert gate.rust_loops(text) == [(4, "for"), (5, "while"), (6, "for"), (7, "for"), (8, "for")]
    assert gate.rust_loops("fn g(v: V) {\n    for A { b: B { c: C { d } } } in v {}\n}\n") == [(2, "for")]


def repo(tmp_path: Path, files: dict[str, str]) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(GATE), "--root", str(root), *args], capture_output=True, text=True)


def test_any_loop_statement_fails_and_is_named_by_file_and_line(tmp_path: Path) -> None:
    root = repo(
        tmp_path,
        {
            "pkg/a.py": "x = 1\nfor y in z:\n    pass\n",
            "web/b.ts": "const x = 1;\n\nwhile (x) {}\n",
            "src/lib.rs": "fn f() {\n    loop {}\n}\n",
        },
    )
    failed = run(root)
    assert failed.returncode == 1
    assert sorted(failed.stdout.splitlines()) == [
        "pkg/a.py:2: for loop statement",
        "src/lib.rs:2: loop loop statement",
        "web/b.ts:3: while loop statement",
    ]
    assert failed.stderr == "loop gate: FAIL, 3 loop statement(s) in source\n"


def test_loops_in_test_code_and_comprehensions_pass(tmp_path: Path) -> None:
    root = repo(
        tmp_path,
        {
            "pkg/a.py": "x = [y for y in z]\n",
            "tests/test_a.py": "for x in y:\n    pass\n",
            "web/a.test.ts": "for (;;) {}\n",
            "src/lib.rs": "#[cfg(test)]\nmod support;\n#[cfg(test)]\nmod tests {\n    fn t() { loop {} }\n}\n",
            "src/support.rs": "fn f() { loop {} }\n",
        },
    )
    passed = run(root)
    assert passed.returncode == 0
    assert passed.stdout == "loop gate: ok, 0 loop statements in source\n"


def test_unparsable_source_is_an_error(tmp_path: Path) -> None:
    root = repo(tmp_path, {"pkg/bad.py": "def (:\n"})
    refused = run(root)
    assert refused.returncode == 2
    assert refused.stderr.startswith("loop gate: ")
