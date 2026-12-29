#!/usr/bin/env python3
"""Continuum loop gate: fail when first-party source gains a loop statement.

    python3 scripts/_check_no_loops.py            # compare with scripts/loop_baseline.json
    python3 scripts/_check_no_loops.py --update   # lower the baseline to today's counts
    python3 scripts/_check_no_loops.py --list     # every loop statement as path:line: kind

First-party source is tracked Python, TypeScript/JavaScript and Rust outside tests, fixtures, benches, generated
and vendored code; Rust ``#[cfg(test)]`` and ``#[test]`` items are tests. Comprehensions, iterator adapters and
array methods are expressions, not loop statements. The baseline only ratchets down: a file above its baseline
fails, and so does a file below it until ``--update`` records the lower count.

Exit codes: 0 clean, 1 baseline violated, 2 a source file could not be parsed, the baseline is missing, or the arguments are wrong.
Stdlib only and free of loop statements, like the source it checks.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from itertools import accumulate, count, islice
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "scripts/loop_baseline.json"
SCHEMA = "swarm.loop-baseline.v1"
PYTHON = (".py", ".pyi")
SCRIPT = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
RUST = (".rs",)
NOT_SOURCE = re.compile(
    r"(^|/)(tests?|__tests__|fixtures|bench|benches|benchmarks|node_modules|vendor|target|dist|build)/"
    r"|\.(test|spec|bench)\.[cm]?[jt]sx?$|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$|(^|/)tests?\.rs$"
    r"|\.d\.ts$|\.generated\.|^web/generated/|^swarm/_native\.pyi$|^swarm/continuum/phase-state\.machine\.mjs$"
)
Loop = tuple[int, str]


def line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def blank(span: str) -> str:
    return re.sub(r"[^\n]", " ", span)


def python_loops(text: str) -> list[Loop]:
    kinds = {ast.For: "for", ast.AsyncFor: "async for", ast.While: "while"}
    return sorted(
        (node.lineno, kinds[type(node)])
        for node in ast.walk(ast.parse(text))
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While))
    )


# TypeScript and JavaScript -------------------------------------------------------------------------------------------

_JS_SKIP = re.compile(r"\s+|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)")
_JS_STRING = re.compile(r"\"(?:\\[\s\S]|[^\"\\\n])*\"?|'(?:\\[\s\S]|[^'\\\n])*'?")
_JS_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*")
_JS_TEMPLATE_TEXT = re.compile(r"(?:\\[\s\S]|[^`\\$]|\$(?!\{))*")
_JS_WORD = re.compile(r"[A-Za-z_$\u0080-\uffff][\w$\u0080-\uffff]*|\d[\w.]*")
_VALUE = "<value>"
_REGEX_AFTER = frozenset(
    {"return", "typeof", "case", "of", "in", "instanceof", "new", "delete", "void", "throw", "yield", "await",
     "else", "do"}
)


def script_tokens(text: str) -> list[tuple[int, str]]:
    """Code tokens of a script with their offsets: comments dropped, literals collapsed, template code kept."""
    tokens: list[tuple[int, str]] = []

    def after_value() -> bool:
        last = tokens[-1][1] if tokens else "("
        return last in (")", "]", "}", _VALUE) or bool(_JS_WORD.fullmatch(last)) and last not in _REGEX_AFTER

    def template(pos: int) -> int:
        end = _JS_TEMPLATE_TEXT.match(text, pos).end()  # type: ignore[union-attr]  # always matches
        if end >= len(text):
            return len(text)  # unterminated template: the rest is template text, consume to EOF
        if text.startswith("${", end):
            inner_end = code(end + 2, closing=True)
            return len(text) if inner_end >= len(text) else template(inner_end)
        return end + 1

    def code(pos: int, closing: bool) -> int:
        depth = 0

        def step() -> int | None:
            nonlocal pos, depth
            if pos >= len(text):
                return len(text)  # EOF sentinel: ends this code() without skipping a character
            if skip := _JS_SKIP.match(text, pos):
                pos = skip.end()
                return None
            char = text[pos]
            literal = _JS_STRING.match(text, pos) if char in "\"'" else None
            if char == "/" and not after_value():
                literal = _JS_REGEX.match(text, pos)
            if literal:
                tokens.append((pos, _VALUE))
                pos = literal.end()
                return None
            if char == "`":
                tokens.append((pos, _VALUE))
                pos = template(pos + 1)
                return None
            if char == "}" and closing and depth == 0:
                return pos + 1
            depth += {"{": 1, "}": -1}.get(char, 0)
            word = _JS_WORD.match(text, pos)
            token = word.group() if word else char
            tokens.append((pos, token))
            pos += len(token)
            return None

        return next(end for end in (step() for _ in count()) if end is not None)

    code(0, closing=False)
    return tokens


def script_loops(text: str) -> list[Loop]:
    if not re.search(r"\b(for|while|do)\b", text):
        return []
    tokens = script_tokens(text)
    words = [word for _, word in tokens]

    def after_parens(index: int) -> int | None:
        """Index just past the `)` matching the `(` at index+1, or None."""
        depths = accumulate(1 if w == "(" else -1 if w == ")" else 0 for w in islice(words, index + 1, None))
        end = next((index + 2 + offset for offset, depth in enumerate(depths) if depth == 0), None)
        return end

    def kind(index: int) -> str | None:
        word, after = words[index], words[index + 1 : index + 3]
        if index and words[index - 1] in (".", "?."):
            return None
        if index >= 2 and words[index - 2 : index] == ["?", "."]:  # `?.` tokenises as `?` + `.`
            return None
        if word == "for" and after[:1] == ["("]:
            return "for"
        if word == "for" and after == ["await", "("]:
            return "for await"
        if word == "while" and after[:1] == ["("]:
            return "while"
        if word == "do":
            if not after or after[0] in (":", ",", "}", "="):
                return None  # a property, shorthand or destructured name, not a statement
            if after[0] == "(":
                end = after_parens(index)
                if end is None or end >= len(words):
                    return None
                close = words[end]
                if close == "{":
                    return None  # a method named do
                if close == ";" and end + 1 < len(words) and words[end + 1] == "while":
                    return "do"  # `do (stmt); while (...)`
                if close in (":", ";", ",", ")", "=", "=>"):
                    return None  # a call to a helper named do, or a TS overload/interface signature
                return "do"
            return "do"  # bare body: `do stmt; while (...)` counts too, not only `do { ... }`
        return None

    return [
        (line_of(text, offset), found)
        for index, (offset, word) in enumerate(tokens)
        if word in ("for", "while", "do") and (found := kind(index))
    ]


# Rust ----------------------------------------------------------------------------------------------------------------

_RUST_LITERAL = re.compile(
    r"""//[^\n]*|/\*|\b(?:br|cr|r)(\#*)"[\s\S]*?"\1|\b[bc]"(?:\\[\s\S]|[^"\\])*"|"(?:\\[\s\S]|[^"\\])*\""""
    r"""|b?'(?:\\(?:u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|.)|[^'\\\n])'"""
)
_RUST_TEST = re.compile(r"#\s*\[\s*(?:cfg\s*\(\s*(?:all\s*\(\s*)?test\b|(?:\w+\s*::\s*)?test\b)[^\]]*\]")
_RUST_TEST_MODULE = re.compile(r"#\s*\[\s*cfg\s*\(\s*test\b[^\]]*\]\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(\w+)\s*;")
_RUST_LOOP = re.compile(
    # A for pattern may contain `=` (range patterns such as `1..=5`, bindings) and braces
    # nested two deep (struct destructuring); a lone `{...}` group alone is not the pattern.
    # The pattern is only looked ahead at, so an `impl ... for` header cannot consume later loops,
    # and `in` needs no surrounding space: `for x in(0..3)`, `for (a, b)in v`.
    r"(?<![\w.])(?:(?P<for>for\b)(?!\s*<)(?=(?:[^;{}]|\{[^{}]*\}|\{[^{}]*\{[^{}]*\}[^{}]*\})+?(?<![\w$])in\b)"
    r"|(?P<while>while)\b|(?P<loop>loop)\s*\{)"
)
_RUST_IMPL_BEFORE = re.compile(r"\bimpl\b[^;{}]*$")


def comment_end(text: str, start: int) -> int:
    """The end of the (nestable) block comment opened just before ``start``."""
    markers = list(re.finditer(r"/\*|\*/", text[start:]))
    depths = accumulate((1 if m.group() == "/*" else -1 for m in markers), initial=1)
    next(depths)
    return next((start + m.end() for m, depth in zip(markers, depths) if depth == 0), len(text))


def rust_code(text: str) -> str:
    """``text`` with comments, strings and chars blanked; line breaks are kept."""
    pieces: list[str] = []
    cursor = 0

    def step() -> bool | None:
        nonlocal cursor
        match = _RUST_LITERAL.search(text, cursor)
        if match is None:
            pieces.append(text[cursor:])
            return True
        end = comment_end(text, match.end()) if match.group() == "/*" else match.end()
        pieces.extend((text[cursor : match.start()], blank(text[match.start() : end])))
        cursor = end
        return None

    next(end for end in (step() for _ in count()) if end is not None)
    return "".join(pieces)


def item_end(code: str, start: int) -> int:
    """The end of the item that starts at ``start``: its ``;`` or the brace closing its body."""
    depth = 0

    def closes(token: re.Match[str]) -> int | None:
        nonlocal depth
        char = token.group()
        if depth == 0 and char in (";", ",", "}"):
            return token.end()  # `,`/`}` bound a field/variant item with no `;` or body (e.g. `#[cfg(test)]` on a field)
        if depth == 0 and char == "{":
            braces = list(re.finditer(r"[{}]", code[token.start() :]))
            levels = accumulate(1 if m.group() == "{" else -1 for m in braces)
            return next((token.start() + m.end() for m, level in zip(braces, levels) if level == 0), len(code))
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(char, 0)
        return None

    tokens = re.compile(r"[{};,()\[\]]").finditer(code, start)
    return next((end for end in map(closes, tokens) if end is not None), len(code))


def strip_tests(code: str) -> str:
    spans = [(m.start(), item_end(code, m.end())) for m in _RUST_TEST.finditer(code)]
    chars = list(code)
    any(chars.__setitem__(slice(a, b), blank(code[a:b])) for a, b in spans)
    return "".join(chars)


def rust_loops(text: str) -> list[Loop]:
    code = strip_tests(rust_code(text))

    def is_loop(m: re.Match[str]) -> bool:
        # `impl Trait for Type { ... }` is a header, not a loop: skip a `for` in the same item
        # segment (since the last `;`/`{`/`}`) as an `impl`, however many lines that segment spans.
        # A `for` after an intervening `{`/`}`/`;` (e.g. in a method body) starts a fresh segment.
        start = max(code.rfind(mark, 0, m.start()) for mark in ";{}") + 1
        return m.lastgroup != "for" or not _RUST_IMPL_BEFORE.search(code[start:m.start()])

    return [(line_of(code, m.start()), m.lastgroup or "loop") for m in _RUST_LOOP.finditer(code) if is_loop(m)]


# Gate ----------------------------------------------------------------------------------------------------------------


def sources(root: Path) -> list[str]:
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True).stdout
    names = listed.decode().split("\0")
    wanted = PYTHON + SCRIPT + RUST
    return sorted(n for n in names if n.endswith(wanted) and not NOT_SOURCE.search(n) and (root / n).is_file())


def test_module_files(root: Path, files: list[str]) -> set[str]:
    """Rust files that hold a module only compiled under ``cfg(test)``."""
    declared = [
        (Path(name).parent, Path(name).stem, module)
        for name in files
        if name.endswith(RUST)
        for module in _RUST_TEST_MODULE.findall((root / name).read_text(encoding="utf-8"))
    ]
    roots = [candidate for parent, stem, module in declared for candidate in (parent / module, parent / stem / module)]
    return {n for n in files if any(Path(n) == r.with_suffix(".rs") or Path(n).is_relative_to(r) for r in roots)}


def loops_in(path: Path) -> list[Loop]:
    text = path.read_text(encoding="utf-8")
    if path.suffix in PYTHON:
        return python_loops(text)
    return rust_loops(text) if path.suffix in RUST else script_loops(text)


def scan(root: Path) -> dict[str, list[Loop]]:
    files = sources(root)
    tests = test_module_files(root, files)
    return {name: found for name in files if name not in tests and (found := loops_in(root / name))}


def read_baseline(path: Path) -> dict[str, int] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA or not isinstance(data.get("files"), dict):
        raise ValueError(f"{path}: not a {SCHEMA} document")
    return {str(k): int(v) for k, v in data["files"].items()}


def baseline_tracked(root: Path) -> bool:
    """True when the baseline is recorded in HEAD or the index, so its absence on disk means deleted, not bootstrap."""
    in_head = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"HEAD:{BASELINE}"], capture_output=True)
    tracked = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "--", BASELINE],
                             capture_output=True)
    return in_head.returncode == 0 or tracked.returncode == 0


def write_baseline(path: Path, counts: dict[str, int]) -> None:
    path.write_text(json.dumps({"schema": SCHEMA, "files": dict(sorted(counts.items()))}, indent=1) + "\n")


def report(found: dict[str, list[Loop]], baseline: dict[str, int]) -> int:
    counts = {name: len(loops) for name, loops in found.items()}
    raised = sorted(name for name, n in counts.items() if n > baseline.get(name, 0))
    lowered = sorted(name for name, n in baseline.items() if counts.get(name, 0) < n)
    sys.stdout.write("".join(f"{name}:{line}: {kind} loop statement\n" for name in raised for line, kind in found[name]))
    sys.stdout.write("".join(f"{name}: {counts[name]} loop statements, baseline {baseline.get(name, 0)}\n" for name in raised))
    sys.stdout.write("".join(f"{name}: baseline {baseline[name]} is stale, now {counts.get(name, 0)}\n" for name in lowered))
    total = sum(counts.values())
    if raised:
        print(f"loop gate: FAIL, {len(raised)} file(s) gained loop statements ({total} in source)", file=sys.stderr)
        return 1
    if lowered:
        print("loop gate: FAIL, run python3 scripts/_check_no_loops.py --update to lower the baseline", file=sys.stderr)
        return 1
    print(f"loop gate: ok, {total} loop statements in source")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0], allow_abbrev=False)
    parser.add_argument("--root", type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true", help="lower the baseline to the current counts")
    mode.add_argument("--list", action="store_true", help="print every loop statement")
    args = parser.parse_args(argv)
    path = args.root / BASELINE
    try:
        found = scan(args.root)
        baseline = read_baseline(path)
    except (SyntaxError, ValueError, subprocess.CalledProcessError, OSError) as error:
        print(f"loop gate: {error}", file=sys.stderr)
        return 2
    if args.list:
        print("".join(f"{n}:{line}: {kind}\n" for n, loops in found.items() for line, kind in loops), end="")
        return 0
    counts = {name: len(loops) for name, loops in found.items()}
    if args.update:
        if baseline is None and baseline_tracked(args.root):
            print(f"loop gate: refusing to recreate deleted tracked baseline {BASELINE}; restore it instead", file=sys.stderr)
            return 2
        raised = sorted(n for n, c in counts.items() if baseline is not None and c > baseline.get(n, 0))
        if raised:
            print(f"loop gate: refusing to raise the baseline for {', '.join(raised)}", file=sys.stderr)
            return 1
        write_baseline(path, counts)
        print(f"loop gate: baseline written, {sum(counts.values())} loop statements")
        return 0
    if baseline is None:
        print(f"loop gate: missing baseline {BASELINE}; restore it or run python3 scripts/_check_no_loops.py --update", file=sys.stderr)
        return 2
    return report(found, baseline)


if __name__ == "__main__":
    sys.exit(main())
