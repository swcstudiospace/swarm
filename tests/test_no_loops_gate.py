"""The loop gate: what counts as a loop statement in each language, and the ratchet."""
from __future__ import annotations

import json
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


def test_ratchet_only_goes_down(tmp_path: Path) -> None:
    root = repo(
        tmp_path,
        {
            "scripts/keep.json": "",
            "pkg/a.py": "for x in y:\n    pass\n",
            "tests/test_a.py": "for x in y:\n    pass\n",
            "src/lib.rs": "#[cfg(test)]\nmod support;\n",
            "src/support.rs": "fn f() { loop {} }\n",
        },
    )
    assert run(root, "--update").returncode == 0
    baseline = json.loads((root / "scripts/loop_baseline.json").read_text())
    assert baseline["files"] == {"pkg/a.py": 1}
    assert run(root).returncode == 0

    (root / "pkg/a.py").write_text("for x in y:\n    pass\nwhile x:\n    pass\n")
    raised = run(root)
    assert raised.returncode == 1
    assert "pkg/a.py:3: while loop statement" in raised.stdout
    assert run(root, "--update").returncode == 1

    (root / "pkg/a.py").write_text("x = [y for y in z]\n")
    stale = run(root)
    assert stale.returncode == 1
    assert "baseline 1 is stale" in stale.stdout
    assert run(root, "--update").returncode == 0
    assert run(root).returncode == 0


def test_report_emits_no_extra_newline(capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.report({}, {}) == 0
    assert capsys.readouterr().out == "loop gate: ok, 0 loop statements in source\n"
    assert gate.report({"a.py": [(2, "for")]}, {}) == 1
    captured = capsys.readouterr()
    assert captured.out == "a.py:2: for loop statement\na.py: 1 loop statements, baseline 0\n"
    assert not captured.out.endswith("\n\n")


def test_missing_baseline_is_an_error_and_deleted_tracked_baseline_is_not_recreated(tmp_path: Path) -> None:
    root = repo(tmp_path, {"pkg/a.py": "x = 1\n", "scripts/tool.py": "y = 2\n"})
    missing = run(root)
    assert missing.returncode == 2
    assert "missing baseline" in missing.stderr
    assert run(root, "--list").returncode == 0  # listing needs no baseline
    assert run(root, "--update").returncode == 0  # bootstrap: baseline never tracked
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "b"],
                   check=True)
    (root / "scripts" / "loop_baseline.json").unlink()
    refused = run(root, "--update")
    assert refused.returncode == 2
    assert "deleted tracked baseline" in refused.stderr
    assert not (root / "scripts" / "loop_baseline.json").exists()


def test_a_baseline_that_is_not_an_object_is_an_error(tmp_path: Path) -> None:
    root = repo(tmp_path, {"scripts/loop_baseline.json": "[]\n", "pkg/a.py": "x = 1\n"})
    refused = run(root)
    assert refused.returncode == 2 and "not a swarm.loop-baseline.v1 document" in refused.stderr
    (root / "scripts/loop_baseline.json").write_text('{"schema": "swarm.loop-baseline.v1", "files": {"pkg/a.py": null}}\n')
    assert run(root).returncode == 2


def test_unparsable_source_is_an_error(tmp_path: Path) -> None:
    root = repo(tmp_path, {"pkg/bad.py": "def (:\n"})
    assert run(root).returncode == 2
