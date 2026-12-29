#!/usr/bin/env python3
"""A26 - lint Solidity sources in a repository for unpinned pragmas, tx.origin, selfdestruct, delegatecall, unchecked low-level calls and missing events (heuristic; optional slither/forge are reported as skipped when absent).

Scans *.sol files under --root/--path (never symlinks, at most 2000 files, files above 1 MiB and binaries skipped,
Foundry test/script files *.t.sol / *.s.sol and dependency directories skipped) with a comment-aware Solidity reader
and reports findings {id, severity, summary, location}. Read-only. Stdlib only; slither and forge are only looked up on
PATH (never required, never invoked): `skipped:tool-missing` when absent.

It is also the shared Solidity analysis engine of the A26 tools (swarm/tools/a26_tools.py loads it through
`support.script`): the source reader, NatSpec reader, guard and event analysis and the pragma range / known-bug rules
live here so the lint and the tools apply identical rules. Heuristic, not a compiler: it reads text, resolves no imports.
Public source for the pragma table: https://docs.soliditylang.org/en/latest/bugs.html (bugs_by_version.json).
`status` is `fail` when any major or blocker finding exists (exit code 1). `--dry-run` prints deterministic output and
reads nothing.
"""
from __future__ import annotations

import bisect
import os
import re
import shutil
import stat
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import reduce
from itertools import accumulate, chain, islice, repeat, takewhile
from operator import itemgetter
from pathlib import Path
from typing import TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.script_base import AgentScript  # noqa: E402
from swarm.scan_status import incomplete_findings, scan_status  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

MAX_FILE_BYTES = 1 << 20  # 1 MiB
MAX_FILES = 2000
MAX_FINDINGS = 1000
SKIP_DIRS = frozenset({".git", "node_modules", "lib", "out", "cache", "artifacts", "broadcast", "typechain", "typechain-types",
                       "coverage", "build", "dist", "__pycache__", ".swarm", ".venv", "venv"})
SEVERITIES = ("info", "minor", "major", "blocker")
SEV_RANK = {name: rank for rank, name in enumerate(SEVERITIES)}

# --------------------------------------------------------------------------------------------------------------------
# Scanning helpers
# --------------------------------------------------------------------------------------------------------------------

_T = TypeVar("_T")


def _resume(step: Callable[[int], tuple[_T, int] | None], start: int) -> Iterator[_T]:
    """Lazy items of a scan that resumes where its previous item ended: step(pos) -> (item, next pos), or None to stop."""
    pos = start

    def item() -> _T | None:
        nonlocal pos
        found = step(pos)
        if found is None:
            return None
        value, pos = found
        return value

    return iter(item, None)


def _outward(start: int, parent: Mapping[int, int] | Sequence[int]) -> Iterator[int]:
    """`start`, parent[start], parent[parent[start]], ...: each link is followed only when the next item is asked for."""
    return accumulate(repeat(None), lambda node, _: parent[node], initial=start)


def _nesting(tokens: Iterable[re.Match], openers: str = "([{", closers: str = ")]}") -> Iterator[tuple[int, re.Match]]:
    """(bracket depth after the token, token) of each token, lazily."""
    seen = accumulate(tokens, lambda last, m: (last[0] + (m[0] in openers) - (m[0] in closers), m), initial=(0, None))
    return islice(seen, 1, None)


def _paren_depth(depth: int, token: str) -> int:
    """Parenthesis depth after `token`; a ')' with nothing open is ignored."""
    if token == "(":
        return depth + 1
    return max(depth - 1, 0) if token == ")" else depth


# --------------------------------------------------------------------------------------------------------------------
# Source reader: comments and string contents blanked (same length, same newlines) so offsets map to the raw text.
# --------------------------------------------------------------------------------------------------------------------

# a comment, or a string literal that ends at its closing quote, at a newline or at the end of the source
_COMMENT_OR_STRING = re.compile(
    r"""//[^\n]*|/\*(?:.*?\*/|.*)"""
    r"""|(?P<quote>["'])(?P<body>(?<=")[^"\\\n]*+(?:\\.?[^"\\\n]*+)*+|(?<=')[^'\\\n]*+(?:\\.?[^'\\\n]*+)*+)(?P<close>(?P=quote)?)""",
    re.S)
_NOT_NEWLINE = re.compile(r"[^\n]")


def _blank(m: re.Match) -> str:
    quote = m["quote"]
    if quote is None:
        return _NOT_NEWLINE.sub(" ", m[0])
    return quote + _NOT_NEWLINE.sub(" ", m["body"]) + m["close"]


def strip_source(text: str) -> str:
    """Blank comments and string/hex/unicode literal contents; keep quotes, newlines and the exact length."""
    return _COMMENT_OR_STRING.sub(_blank, text)


_NEWLINES: tuple[str, list[int]] = ("", [])


def line_of(text: str, pos: int) -> int:
    """1-based line of offset `pos`; the newline offsets of the text last asked about are indexed once (a file with many findings
    must not rescan itself for each one)."""
    global _NEWLINES
    cached = _NEWLINES
    if cached[0] is not text:
        cached = _NEWLINES = (text, [i for i, c in enumerate(text) if c == "\n"])
    return bisect.bisect_left(cached[1], pos) + 1


_PAIRS = {"(": ")", "{": "}", "[": "]"}
_PAIR_TOKENS = {"(": re.compile(r"[()]"), "{": re.compile(r"[{}]"), "[": re.compile(r"[\[\]]")}


def match_close(clean: str, open_idx: int) -> int:
    """Index of the bracket closing clean[open_idx], or -1 when unbalanced."""
    opener = clean[open_idx]
    closer = _PAIRS[opener]
    tokens = _PAIR_TOKENS[opener].finditer(clean, open_idx)
    return next((m.start() for depth, m in _nesting(tokens, opener, closer) if depth == 0), -1)


def _slots(text: str, sep: str = ",") -> list[str]:
    """`text` split on `sep` outside (), [] and {}, empty pieces kept: `(, data)` has no success slot in front."""
    tokens = re.finditer(r"[()\[\]{}]|" + re.escape(sep), text)
    cuts = [m.span() for depth, m in _nesting(tokens) if depth == 0 and m[0] == sep]
    return [text[a:b] for a, b in zip([0, *(end for _, end in cuts)], [*(start for start, _ in cuts), len(text)])]


def split_top(text: str, sep: str = ",") -> list[str]:
    """Split on `sep` outside (), [] and {}; empty input gives []."""
    return [p.strip() for p in _slots(text, sep) if p.strip()]


# --------------------------------------------------------------------------------------------------------------------
# Declarations
# --------------------------------------------------------------------------------------------------------------------

_DECL_HEAD = re.compile(r"\b(abstract\s+)?(contract|interface|library)\s+([A-Za-z_$][\w$]*)")
_VISIBILITY = frozenset({"public", "external", "internal", "private"})
_MUTABILITY = frozenset({"pure", "view", "payable"})
_LOCATIONS = frozenset({"memory", "calldata", "storage"})
_VAR_ATTRS = frozenset({"public", "private", "internal", "constant", "immutable", "transient"})
_NOT_MODIFIERS = _VISIBILITY | _MUTABILITY | {"virtual", "override", "returns"}
_IDENT = r"[A-Za-z_$][\w$]*"
_SKIP_MEMBERS = re.compile(r"(struct|enum|using|type|import|pragma)\b")


def _norm_type(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def _parse_param(part: str) -> tuple[str, str] | None:
    tokens = [t for t in part.split() if t not in _LOCATIONS and t != "indexed"]
    if not tokens:
        return None
    type_tokens = [tokens[0]]
    rest = tokens[1:]
    if rest and rest[0] == "payable":
        type_tokens.append("payable")
        rest = rest[1:]
    return " ".join(type_tokens), rest[-1] if rest else ""


def _parse_params(text: str) -> list[tuple[str, str]]:
    """[(type, name)] of a parameter list; the name is "" for unnamed parameters."""
    return [param for part in split_top(text) if (param := _parse_param(part))]


def _doc_line(line: str) -> str:
    """One line of a `/** */` block without its comment markers."""
    s = line.strip()
    s = s[3:] if s.startswith("/**") else s
    s = s[:-2] if s.endswith("*/") else s
    s = s.strip()
    return s[1:].strip() if s.startswith("*") else s


def _doc_before(lines: list[str], idx: int, col: int) -> str:
    """NatSpec text directly above the declaration on 0-based line idx ("" when none)."""
    if lines[idx][:col].strip():
        return ""
    above = (lines[i].strip() for i in range(idx - 1, -1, -1))
    collected = [s[3:].strip() for s in takewhile(lambda s: s.startswith("///"), above)]
    if collected:
        return "\n".join(reversed(collected))
    i = idx - 1
    if i >= 0 and lines[i].strip().endswith("*/"):
        j = next((j for j in range(i, -1, -1) if "/*" in lines[j]), -1)
        if j >= 0 and lines[j].strip().startswith("/**") and not lines[j].strip().startswith("/**/"):
            return "\n".join(map(_doc_line, lines[j:i + 1]))
    return ""


def parse_natspec(doc: str) -> dict:
    """{'notice','inheritdoc','dev': bool, 'params': [names], 'returns': int} from NatSpec text."""
    parts = (s[1:].partition(" ") for line in doc.split("\n") if (s := line.strip()).startswith("@"))
    tagged = [(tag, rest.strip()) for tag, _, rest in parts]
    tags = Counter(tag for tag, _ in tagged)
    params = [rest.split(None, 1)[0] if rest else "" for tag, rest in tagged if tag == "param"]
    return {"notice": "notice" in tags, "inheritdoc": "inheritdoc" in tags, "dev": "dev" in tags, "params": params,
            "returns": tags["return"]}


_HEADER_WORD = re.compile(r"(" + _IDENT + r")(\s*\()?")


def _header_words(tail: str) -> Iterator[tuple[str, str]]:
    """(identifier, text of the parentheses that follow it, or "") of each word of a function header's tail. A parenthesised
    argument is consumed whole (the search resumes after its `)`), so words inside it are never yielded."""

    def word(pos: int) -> tuple[tuple[str, str], int] | None:
        m = _HEADER_WORD.search(tail, pos)
        if m is None:
            return None
        if m[2] is None:
            return (m[1], ""), m.end()
        open_ = m.end() - 1
        end = match_close(tail, open_)
        end = len(tail) - 1 if end < 0 else end
        return (m[1], tail[open_ + 1:end].strip()), end + 1

    return _resume(word, 0)


def _parse_function_header(kind: str, name: str, header: str, open_paren: int) -> dict:
    close = match_close(header, open_paren)
    close = len(header) - 1 if close < 0 else close
    params = _parse_params(header[open_paren + 1:close])
    words = list(_header_words(header[close + 1:]))
    idents = {ident for ident, _ in words}
    visibility = next((ident for ident, _ in reversed(words) if ident in _VISIBILITY), "")
    mutability = next((ident for ident, _ in reversed(words) if ident in _MUTABILITY), "nonpayable")
    returns = _parse_params(next((args for ident, args in reversed(words) if ident == "returns"), ""))
    modifiers = [(ident, args) for ident, args in words if ident not in _NOT_MODIFIERS]
    if kind in ("fallback", "receive"):
        visibility = visibility or "external"
    return {"params": params, "returns": returns, "visibility": visibility, "mutability": mutability,
            "modifiers": modifiers, "virtual": "virtual" in idents, "override": "override" in idents}


_HEADER_PUNCTUATION = re.compile(r"[(){;]")


def _header_end(clean: str, lo: int, hi: int) -> int | None:
    """Offset of the first `{` or `;` outside parentheses in clean[lo:hi], or None."""
    tokens = _HEADER_PUNCTUATION.finditer(clean, lo, hi)
    return next((m.start() for depth, m in _nesting(tokens, "(", ")") if depth <= 0 and m[0] in "{;"), None)


def _members(clean: str, lo: int, hi: int):
    """Yield (header_start, header, body_range | None) for each member of a contract body at nesting depth 0."""

    def member(i: int) -> tuple[tuple[int, str, tuple[int, int] | None], int] | None:
        if i >= hi:
            return None
        j = _header_end(clean, i, hi)
        if j is None:
            return None
        header = clean[i:j]
        stripped = header.lstrip()
        start = i + (len(header) - len(stripped))
        if clean[j] == ";":
            return (start, stripped, None), j + 1
        close = match_close(clean, j)
        close = hi - 1 if close < 0 or close >= hi else close
        return (start, stripped, (j + 1, close)), close + 1

    yield from _resume(member, lo)


def _declaration(clean: str, lines: list[str], contract_kind: str, start: int, header: str,
                 body_range: tuple[int, int] | None) -> tuple[str, dict] | None:
    """(contract list the member belongs to, its entry) of one member of a contract body; None for any other member."""
    line_no = line_of(clean, start)
    idx = line_no - 1
    col = start - (clean.rfind("\n", 0, start) + 1)
    doc = parse_natspec(_doc_before(lines, idx, col)) if header else None
    fm = re.match(r"function\s+(" + _IDENT + r")\s*\(", header)
    sm = re.match(r"(constructor|fallback|receive)\s*\(", header)
    um = re.match(r"function\s*\(", header)  # `function () external payable`: the fallback of solc before 0.6
    mm = re.match(r"modifier\s+(" + _IDENT + r")", header)
    em = re.match(r"event\s+(" + _IDENT + r")\s*\(", header)
    rm = re.match(r"error\s+(" + _IDENT + r")\s*\(", header)
    if fm or sm or um:
        if fm:
            kind, name = "function", fm.group(1)
            open_paren = fm.end() - 1
        elif sm:
            kind, name = sm.group(1), sm.group(1)
            open_paren = sm.end() - 1
        else:
            assert um is not None
            kind, name = "fallback", "fallback"
            open_paren = um.end() - 1
        parsed = _parse_function_header(kind, name, header, open_paren)
        body = clean[body_range[0]:body_range[1]] if body_range else ""
        if contract_kind == "interface" and not parsed["visibility"]:
            parsed["visibility"] = "external"
        if kind == "function" and not parsed["visibility"]:
            parsed["visibility"] = "public"
        parsed.update({"kind": kind, "name": name, "body": body, "has_body": body_range is not None,
                       "body_span": body_range or (0, 0), "line": line_no, "doc": doc,
                       "signature": f"{name}({','.join(_norm_type(t) for t, _ in parsed['params'])})"})
        return "functions", parsed
    if mm:
        return "functions", {"kind": "modifier", "name": mm.group(1), "params": [], "returns": [],
                             "visibility": "", "mutability": "nonpayable", "modifiers": [],
                             "virtual": False, "override": False,
                             "body": clean[body_range[0]:body_range[1]] if body_range else "",
                             "has_body": body_range is not None, "body_span": body_range or (0, 0),
                             "line": line_no, "doc": doc, "signature": mm.group(1)}
    if em:
        params = _parse_params(header[em.end() - 1 + 1:header.rfind(")")]) if ")" in header else []
        return "events", {"name": em.group(1), "params": params, "line": line_no, "doc": doc,
                          "signature": f"{em.group(1)}({','.join(_norm_type(t) for t, _ in params)})"}
    if rm:
        params = _parse_params(header[rm.end() - 1 + 1:header.rfind(")")]) if ")" in header else []
        return "errors", {"name": rm.group(1), "params": params, "line": line_no, "doc": doc,
                          "signature": f"{rm.group(1)}({','.join(_norm_type(t) for t, _ in params)})"}
    if body_range is None and header and not _SKIP_MEMBERS.match(header):
        assign = re.search(r"(?<![=!<>])=(?![=>])", header)
        decl, init = (header[:assign.start()], header[assign.end():]) if assign else (header, "")
        decl = re.sub(r"\boverride\s*\([^)]*\)", " ", decl)
        tokens = [t for t in decl.split() if t != "override"]
        if len(tokens) >= 2:
            name = tokens[-1]
            type_tokens = [t for t in tokens[:-1] if t not in _VAR_ATTRS]
            return "state_vars", {"name": name, "type": _norm_type(" ".join(type_tokens)),
                                  "constant": "constant" in tokens, "immutable": "immutable" in tokens,
                                  "initial_value": bool(init.strip()), "line": line_no}
    return None


def _contract(clean: str, lines: list[str], m: re.Match, open_idx: int) -> tuple[dict, int]:
    """The contract whose head is `m` and whose body opens at `open_idx`, with the offset of the body's closing brace."""
    header = clean[m.end():open_idx]
    close = match_close(clean, open_idx)
    close = len(clean) - 1 if close < 0 else close
    is_part = re.search(r"\bis\b(.*)", header, re.S)
    bases = [name for base in (split_top(is_part.group(1)) if is_part else [])
             if (name := re.sub(r"\(.*", "", base, flags=re.S).strip().split(".")[-1])]
    contract = {"name": m.group(3), "kind": m.group(2), "abstract": bool(m.group(1)), "bases": bases,
                "line": line_of(clean, m.start())}
    members = [found for start, member_header, body_range in _members(clean, open_idx + 1, close)
               if (found := _declaration(clean, lines, contract["kind"], start, member_header, body_range))]
    contract.update({bucket: [entry for held, entry in members if held == bucket]
                     for bucket in ("functions", "events", "errors", "state_vars")})
    return contract, close


def parse_source(raw: str) -> list[dict]:
    """Contracts of a Solidity source: {name, kind, abstract, bases, line, functions, events, errors, state_vars}.

    A function is {kind, name, signature, params, returns, visibility, mutability, modifiers, virtual, override, body,
    has_body, line, doc}; `body` is the comment-free body text. Heuristic: no imports are resolved."""
    clean = strip_source(raw)
    lines = raw.split("\n")
    # Every declaration head is found in one scan; each header then runs to the first `{`/`;` without crossing the next
    # head. A header padded past any fixed bound (a long comment blanks to equal-length spaces, a long inheritance list)
    # is still parsed, while a run of body-less `contract a` keywords costs linear time instead of one rescan per keyword.
    heads = list(_DECL_HEAD.finditer(clean))
    head_starts = [m.start() for m in heads]

    def body_brace(k: int) -> int:
        limit = heads[k + 1].start() if k + 1 < len(heads) else len(clean)
        brace = clean.find("{", heads[k].end(), limit)
        semi = clean.find(";", heads[k].end(), limit)
        # a forward reference or a keyword with no body: nothing to check, never silently part of a check
        return -1 if brace < 0 or (semi >= 0 and semi < brace) else brace

    def next_contract(pos: int) -> tuple[dict, int] | None:
        # heads before `pos` sit inside the body of a contract that is already parsed
        found = next(((heads[k], brace) for k in range(bisect.bisect_left(head_starts, pos), len(heads))
                      if (brace := body_brace(k)) >= 0), None)
        if found is None:
            return None
        contract, close = _contract(clean, lines, *found)
        return contract, close + 1

    contracts = list(_resume(next_contract, 0))
    declared = frozenset(m.group(1) for m in _TYPE_DECL.finditer(clean))  # the names of this source's structs, enums and contracts
    kernel.each(lambda fn: fn.update(types=declared), chain.from_iterable(c["functions"] for c in contracts))
    return contracts


# --------------------------------------------------------------------------------------------------------------------
# Events and access guards
# --------------------------------------------------------------------------------------------------------------------

_CALL = re.compile(r"(?<![\w.$])(" + _IDENT + r")\s*\(")
_NOT_CALLS = frozenset({"if", "for", "while", "require", "assert", "revert", "return", "emit", "new", "address", "payable",
                        "keccak256", "abi", "type", "uint", "uint256", "int", "int256", "bytes", "bytes32", "bool", "string",
                        "unchecked", "assembly", "mapping", "delete", "else", "do", "try", "catch", "ecrecover", "sha256",
                        "ripemd160", "addmod", "mulmod", "gasleft", "blockhash", "selfdestruct", "super", "this"})
_NON_ACCESS_ONLY = frozenset({"onlyProxy", "onlyInitializing", "onlyDelegateCall", "onlyDelegated"})
_ACCESS_NAMES = frozenset({"auth", "requiresAuth", "restricted", "authorized", "isOwner"})
_ROLE_WORDS = r"(?:admin|owner|operator|minter|authori[sz]ed|whitelist|allow|role|governor|guardian|manager|keeper)"


ENTRY_KINDS = ("function", "fallback", "receive")  # externally callable entry points: a fallback or receive can write state too


_TYPE_SPELLING = {"uint": "uint256", "int": "int256", "byte": "bytes1"}  # spellings that solc equates in a signature
_TYPE_SPELLING_RE = re.compile(r"\b(uint|int|byte)\b")


def _hiding_key(fn: dict) -> tuple:
    """What a definition hides in the bases it overrides: a function by its name and parameter types (an overload with other types is
    still inherited, and `uint` is `uint256`), a modifier by its name (Solidity has no modifier overloads)."""
    if fn["kind"] == "modifier":
        return ("modifier", fn["name"])
    return ("function", fn["name"], tuple(_TYPE_SPELLING_RE.sub(lambda m: _TYPE_SPELLING[m.group(1)], t) for t, _ in fn["params"]))


def _direct_parents(contract: dict, by_name: dict[str, dict]) -> list[dict]:
    """The bases of `contract` defined in this source, in the order written (`is A, B` gives A, B)."""
    found = (p for base in contract["bases"] if (p := by_name.get(base)) is not None and p is not contract)
    return list({id(p): p for p in found}.values())


def _c3(name: str, parents: list[dict]) -> list[str]:
    """C3 merge of the parents' linearizations and of the parents themselves, last-written first: Solidity's order. An
    inconsistent order (solc rejects it) keeps the leftover names in the order they were listed."""
    sequences = [list(p["_linearization"]) for p in reversed(parents)] + [[p["name"] for p in reversed(parents)]]
    sequences = [s for s in sequences if s]
    pos = [0] * len(sequences)
    in_tail = Counter(item for s in sequences for item in s[1:])  # how many sequences hold a name after their head

    def take_next() -> str | None:
        chosen = next((s[pos[i]] for i, s in enumerate(sequences) if pos[i] < len(s) and in_tail[s[pos[i]]] == 0), None)
        if chosen is None:
            return None

        def drop_head(i: int) -> None:
            s = sequences[i]
            if pos[i] < len(s) and s[pos[i]] == chosen:
                pos[i] += 1
                if pos[i] < len(s):
                    in_tail[s[pos[i]]] -= 1

        kernel.each(drop_head, range(len(sequences)))
        return chosen

    order = [name, *iter(take_next, None)]
    order.extend(chain.from_iterable(s[p:] for s, p in zip(sequences, pos)))
    return list(dict.fromkeys(order))


def _linearization(contract: dict, by_name: dict[str, dict]) -> list[str]:
    """Solidity's linearization of `contract` over the bases defined in this source, as contract names, most derived first: in
    `contract C is A, B` the base written last (B) comes before A, so B's override of a function of A is the one C sees. Cached on
    each contract as names (no reference cycles). Iterative, so an inheritance chain of any depth is safe; the edge that closes a
    cycle (rejected by solc) is left out."""
    if "_linearization" in contract:
        return contract["_linearization"]
    stack = [(contract, iter(_direct_parents(contract, by_name)))]
    on_path = {id(contract)}

    def visit() -> list[str] | None:
        node, parents = stack[-1]
        parent = next(parents, None)
        if parent is not None:
            if "_linearization" not in parent and id(parent) not in on_path:
                on_path.add(id(parent))
                stack.append((parent, iter(_direct_parents(parent, by_name))))
            return None
        stack.pop()
        on_path.discard(id(node))
        node["_linearization"] = _c3(node["name"], [p for p in _direct_parents(node, by_name) if "_linearization" in p])
        return None if stack else node["_linearization"]  # the last one off the stack is `contract` itself

    return kernel.unfold(visit)


def visible_index(contract: dict, contracts: list[dict]) -> dict[str, list[dict]]:
    """Functions and modifiers `contract` can call or apply: its own and those of its bases defined in this source, the most
    derived first (Solidity's linearization, see _linearization). A definition hides only the base definitions it overrides (see
    _hiding_key), so an inherited overload the child does not redefine stays callable; a same-named callable of an unrelated
    contract is never visible: a guard belongs to the contract that defines it."""
    by_name = {c["name"]: c for c in reversed(contracts)}  # reversed, so the first contract of a name wins
    index: dict[str, list[dict]] = {}
    hidden: set[tuple] = set()

    def offer(fn: dict) -> None:
        index.setdefault(fn["name"], []).append(fn)

    def inherit(current: dict) -> None:
        own = [(fn, _hiding_key(fn)) for fn in current["functions"] if fn["kind"] in ("function", "modifier")]
        kernel.each(offer, [fn for fn, key in own if key not in hidden])
        hidden.update(key for _, key in own)

    kernel.each(inherit, [contract] + [by_name[name] for name in _linearization(contract, by_name)[1:]])
    return index


def _calls_of(fn: dict) -> list[str]:
    """Names `fn` calls without a receiver (internal calls and free functions), first-seen order; cached on the function."""
    cached = fn.get("_calls")
    if cached is None:
        cached = fn["_calls"] = list(dict.fromkeys(
            name for m in _CALL.finditer(fn["body"]) if (name := m.group(1)) not in _NOT_CALLS))
    return cached


def _reachable(fn: dict, index: dict[str, list[dict]]) -> list[dict]:
    """`fn` plus every function of this source it calls, followed transitively (cycles visited once)."""
    seen = {id(fn)}
    order = [fn]

    def discover(target: dict) -> None:
        if target["kind"] == "function" and id(target) not in seen:
            seen.add(id(target))
            order.append(target)

    def expand(current: dict) -> None:
        kernel.each(discover, chain.from_iterable(index.get(name, ()) for name in _calls_of(current)))

    kernel.each(expand, order)  # the list grows while it is walked: a breadth-first search
    return order


def _holding(universe: list[dict], index: dict[str, list[dict]], own) -> set[int]:
    """ids of the functions of `universe` for which `own` holds, or that make a call at which every function it may resolve to
    (see _targets) holds: one such call is enough. A least fixpoint, so a cycle holds only through a witness; each call site is
    counted down once per target, so the work is linear in the call sites."""
    queue = [f for f in universe if own(f)]
    holds = {id(f) for f in queue}
    sites = [(f, targets) for f in universe for m in _CALL.finditer(f["body"])
             if m.group(1) not in _NOT_CALLS and (targets := _targets(f, index, m.group(1), m.end() - 1))]
    left = [len(targets) for _, targets in sites]  # per call site: its targets that do not hold yet
    site_of: dict[int, list[int]] = {}  # id of a function -> the call sites that may target it
    kernel.each_star(lambda sid, site: kernel.each(lambda t: site_of.setdefault(id(t), []).append(sid), site[1]),
                     enumerate(sites))

    def count_down(sid: int) -> None:
        left[sid] -= 1
        caller = sites[sid][0]
        if left[sid] == 0 and id(caller) not in holds:
            holds.add(id(caller))
            queue.append(caller)

    kernel.each(lambda t: kernel.each(count_down, site_of.get(id(t), ())), queue)  # the queue grows while it is drained
    return holds


def _emission_of(contract: dict, contracts: list[dict]) -> dict[int, str]:
    """emission_status of the entry points of one contract."""
    index = visible_index(contract, contracts)
    universe = {id(f): f for fns in index.values() for f in fns if f["kind"] == "function"}
    universe.update((id(fn), fn) for fn in contract["functions"] if fn["kind"] in ENTRY_KINDS)

    def emits(f: dict) -> bool:
        return (bool(re.search(r"\bemit\s+" + _IDENT, f["body"]))
                or any(m in ("initializer", "reinitializer") for m, _ in f["modifiers"]))

    def delegates(f: dict) -> bool:
        return (bool(re.search(r"\bsuper\s*\.", f["body"]))
                or any(n.startswith("_") and n not in index for n in _calls_of(f)))

    emitting = _holding(list(universe.values()), index, emits)
    delegating = _holding(list(universe.values()), index, delegates)
    return {id(fn): "emits" if id(fn) in emitting else "delegated" if id(fn) in delegating else "missing"
            for fn in contract["functions"]
            if fn["kind"] in ENTRY_KINDS and fn["visibility"] in ("public", "external")
            and fn["mutability"] in ("nonpayable", "payable") and fn["has_body"] and fn["body"].strip()}


def emission_status(contracts: list[dict]) -> dict[int, str]:
    """id(function) -> 'emits' | 'delegated' | 'missing' for every state-changing entry point with a body: a public or external
    function, a fallback or a receive.

    'emits': the body, a modifier named initializer/reinitializer, or an internal function it calls (the callables its own
    contract can see, followed transitively, a call counting only when every overload of its name emits) contains `emit`.
    'delegated': it emits nothing visible but calls an underscore-prefixed internal function or `super.` that this source does
    not define (inherited code may emit), under the same every-overload rule. 'missing': neither."""
    return {key: status for contract in contracts if contract["kind"] == "contract"
            for key, status in _emission_of(contract, contracts).items()}


_SENDER = r"(?:msg\.sender|_msgSender\s*\(\s*\))"
_NAME = r"[A-Za-z_$][\w$]{0,63}"
# the other side of a sender comparison: a (member) name, optionally called with no arguments, or address(this); bounded so that
# a pathological run of word characters cannot make the scan quadratic
_RHS = r"(address\s*\(\s*this\s*\)|[A-Za-z_$][\w$]{0,63}(?:\.[A-Za-z_$][\w$]{0,63}){0,4}(?:\s*\(\s*\))?)(?![\w$.(])"
_LHS = r"(?<![\w$.])" + _RHS.replace("(?![\\w$.(])", "")
_AND_PREFIX = r"(?:[^;{|]{0,160}?&&\s*)?"  # `require(amount > 0 && msg.sender == owner)`: earlier conjuncts do not matter
_REQ = r"\b(?:require|assert)\s*\(\s*" + _AND_PREFIX
_REQ_END = r"(?=\s*[),&])"  # a sender check is a whole conjunct: a `||` after it leaves the other branch unguarded
_IF_REVERT = r"\)\s*\{?\s*(?:revert|return)\b"
_NOT_A_PRINCIPAL = frozenset({"tx.origin", "address(0)"})
# a sender equality in either order, the principal in group 1 (`msg.sender == X`) or group 2 (`X == msg.sender`)
_SENDER_EQ = r"(?:" + _SENDER + r"\s*==\s*" + _RHS + r"|" + _LHS + r"\s*==\s*" + _SENDER + r")"
_SENDER_EQ_RE = re.compile(_SENDER_EQ)
# a require/assert whose whole condition is two or more sender equalities joined by `||`; nothing else may precede or follow it
_SENDER_OR_CHAIN = re.compile(r"\b(?:require|assert)\s*\(\s*(" + _SENDER_EQ + r"(?:\s*\|\|\s*" + _SENDER_EQ + r")+)(?=\s*[),])")


_CONTROL_OPEN = re.compile(r"\b(?:if|for|while)\s*\(")
_HEAD_AT = re.compile(r"(?:if|for|while)\s*\(|else\b")  # a control head, or `else`, that starts a brace-less statement
_ELSE = re.compile(r"\belse\b")
_WS = re.compile(r"\s*")
_BLOCK_KEYWORD = re.compile(r"\b(?:unchecked|assembly)$")  # a block after these runs as often as the code around it
# an unconditional exit: `_;` is a modifier's placeholder, so a guard after it never precedes the function body
_TERMINATOR = re.compile(r"\b(?:return|revert|throw)\b|(?<![\w$])_\s*;")


class _Profile:
    """Control-flow facts of one body (see _body_profile): cond[i] is 1 when offset i may not run on every call; terminator is
    the offset of the first unconditional return, revert, throw or `_;` (len(body) when none); paren_match pairs each '(' with
    its ')'; or_top[open] is True when the parenthesis opened at `open` has a top-level `||` before its first comma; brace_match
    pairs each '{' with its '}'; for_spans lists (open, close, end) of each for header, where end is the end of the loop."""

    __slots__ = ("cond", "terminator", "paren_match", "or_top", "brace_match", "for_spans")

    def __init__(self, cond, terminator: int, paren_match: dict[int, int], or_top: dict[int, bool], brace_match: dict[int, int],
                 for_spans: list[tuple[int, int, int]]):
        self.cond = cond
        self.terminator = terminator
        self.paren_match = paren_match
        self.or_top = or_top
        self.brace_match = brace_match
        self.for_spans = for_spans


class _Ends:
    """Offset just past the statement that starts at a given offset of a body. A chain of brace-less control heads (`if (c)`,
    `for (...)`, `else`) is followed once and memoised, so nested heads cost one pass in all."""

    def __init__(self, body: str, paren_match: dict[int, int], brace_match: dict[int, int]):
        self.body = body
        self.paren = paren_match
        self.brace = brace_match
        self.semis = [m.start() for m in re.finditer(r";", body)]
        self.memo: dict[int, int] = {}

    def end_from(self, start: int) -> int:
        body, n = self.body, len(self.body)
        heads: list[int] = []

        def follow(j: int) -> int | kernel.Land[int]:
            if j in self.memo:
                return kernel.Land(self.memo[j])
            m = _HEAD_AT.match(body, j)
            if m is None:
                return kernel.Land(self._statement(j))
            heads.append(j)
            if m.group(0) == "else":
                return _WS.match(body, m.end()).end()
            close = self.paren.get(m.end() - 1)
            return kernel.Land(n) if close is None else _WS.match(body, close + 1).end()

        result = kernel.drive(follow, _WS.match(body, start).end())
        self.memo.update(dict.fromkeys(heads, result))
        return result

    def _statement(self, j: int) -> int:
        n = len(self.body)
        if j >= n:
            return n
        if self.body[j] == "{":
            return self.brace.get(j, n - 1) + 1
        k = bisect.bisect_left(self.semis, j)
        return self.semis[k] + 1 if k < len(self.semis) else n


def _body_profile(body: str) -> _Profile:
    """The control-flow profile of a function or modifier body, computed in one pass over its brackets and control heads.
    A block after an if, else, loop, try or catch, and a brace-less statement under one, may not run on every call; so may
    code after a return, revert or throw that sits in such a block, and the post clause of a for header, which runs after each
    iteration and maybe never (NEW-5). Blocks that always run are bare, unchecked and assembly."""
    n = len(body)
    paren_match: dict[int, int] = {}
    brace_match: dict[int, int] = {}
    or_top: dict[int, bool] = {}
    stack: list[list] = []  # [opener, offset, a top-level || seen, a comma seen] for each open bracket

    def bracket(m: re.Match) -> None:
        token = m.group()
        if token in ("(", "[", "{"):
            stack.append([token, m.start(), False, False])
        elif token in (")", "]", "}"):
            if not stack:
                return
            opener, start, has_or, _ = stack.pop()
            if token == ")" and opener == "(":
                paren_match[start] = m.start()
                or_top[start] = has_or
            elif token == "}" and opener == "{":
                brace_match[start] = m.start()
        elif token == "||":
            if stack and stack[-1][0] == "(" and not stack[-1][3]:
                stack[-1][2] = True
        elif stack and stack[-1][0] == "(":  # a comma
            stack[-1][3] = True

    kernel.each(bracket, re.finditer(r"[(){}\[\]]|\|\||,", body))

    def runs_always(open_: int) -> bool:
        tail = body[max(0, open_ - 200):open_].rstrip()
        # a bare block runs as the code around it does
        return (not tail and open_ < 200) or tail.endswith((";", "{", "}")) or _BLOCK_KEYWORD.search(tail) is not None

    spans = [(open_, close + 1) for open_, close in brace_match.items() if not runs_always(open_)]
    ends = _Ends(body, paren_match, brace_match)
    spans.extend((after, ends.end_from(after)) for m in _CONTROL_OPEN.finditer(body)
                 if (close := paren_match.get(m.end() - 1)) is not None
                 and (after := _WS.match(body, close + 1).end()) < n and body[after] != "{")
    spans.extend((after, ends.end_from(after)) for m in _ELSE.finditer(body)
                 if (after := _WS.match(body, m.end()).end()) < n and body[after] != "{")
    for_heads = [(open_, close) for m in re.finditer(r"\bfor\s*\(", body)
                 if (close := paren_match.get(open_ := m.end() - 1)) is not None]
    # the post clause of a for header runs after each iteration, and maybe never
    spans.extend((semi2 + 1, close) for open_, close in for_heads
                 if (semi1 := body.find(";", open_ + 1, close)) >= 0 and (semi2 := body.find(";", semi1 + 1, close)) >= 0)
    for_spans = [(open_, close, ends.end_from(after) if (after := _WS.match(body, close + 1).end()) < n else n)
                 for open_, close in for_heads]
    diff = [0] * (n + 1)

    def mark(a: int, b: int) -> None:
        diff[a] += 1
        diff[b] -= 1

    kernel.each_star(mark, spans)
    cond = bytearray(map((0).__lt__, accumulate(islice(diff, n))))
    terminator = next((m.start() for m in _TERMINATOR.finditer(body) if not cond[m.start()]), n)
    return _Profile(cond, terminator, paren_match, or_top, brace_match, for_spans)


def _profile_of(fn: dict) -> _Profile:
    """The body profile of a function or modifier, computed once and kept on the dict."""
    profile = fn.get("_profile")
    if profile is None:
        profile = fn["_profile"] = _body_profile(fn["body"])
    return profile


def _guard_sites(body: str, profile: _Profile) -> list[tuple[int, int, str, str]]:
    """(pos, end, label, helper name or "") of every inline sender check in `body`, before the path and helper filters. `pos` is
    where the check's text starts (the path filters use it); `end` is where that text ends."""
    sites: list[tuple[int, int, str, str]] = []

    def single(m: re.Match, label: str, helper: str, require: bool) -> tuple[int, int, str, str] | None:
        if require:  # `require(x || msg.sender == a)`: the disjunct that holds lets the call through with no sender check
            open_ = body.find("(", m.start())
            if open_ not in profile.paren_match or profile.or_top.get(open_, False):
                return None
        return m.start(), m.end(), label, helper

    sites.extend((m.start(), m.end(), "owner", "_checkOwner") for m in re.finditer(r"\b_checkOwner\s*\(\s*\)", body))

    def role_check(m: re.Match) -> tuple[int, int, str, str] | None:
        close = profile.paren_match.get(m.end() - 1)
        if close is None:
            return None
        args = split_top(body[m.end():close])
        # `_checkRole(ROLE)` checks msg.sender itself (the OpenZeppelin convention); `_checkRole(ROLE, msg.sender)` checks the caller;
        # `_checkRole(ROLE, user)` with another account is not the caller's check and gets no credit (N-1)
        if len(args) == 1 or (len(args) == 2 and _SENDER_ACCOUNT.fullmatch(args[1]) is not None):
            return m.start(), close + 1, args[0], "_checkRole"
        return None

    sites.extend(filter(None, map(role_check, re.finditer(r"\b_checkRole\s*\(", body))))

    def allow_checks(lead: str, end: str, require: bool) -> None:
        sites.extend(site for m in re.finditer(lead + r"hasRole\s*\(\s*([^,]{1,120}),\s*" + _SENDER + r"\s*\)" + end, body)
                     if (site := single(m, m.group(1).strip(), "hasRole", require)))
        sites.extend(site for m in re.finditer(lead + r"(" + _NAME + r")\s*\[\s*" + _SENDER + r"\s*\]" + end, body)
                     if re.search(_ROLE_WORDS, m.group(1), re.I)
                     and (site := single(m, f"{m.group(1)}[msg.sender]", "", require)))
        sites.extend(site for m in re.finditer(lead + r"(" + _NAME + r")\s*\(\s*" + _SENDER + r"\s*\)" + end, body)
                     if m.group(1) != "hasRole" and re.search(_ROLE_WORDS, m.group(1), re.I)
                     and (site := single(m, f"{m.group(1)}(msg.sender)", m.group(1), require)))

    kernel.each_star(allow_checks, ((_REQ, _REQ_END, True), (r"\bif\s*\(\s*!\s*", r"\s*" + _IF_REVERT, False)))

    def equality_checks(pattern: str, require: bool) -> None:
        sites.extend(site for m in re.finditer(pattern, body)
                     if (who := re.sub(r"\s+", "", m.group(1))) not in _NOT_A_PRINCIPAL
                     and (site := single(m, f"msg.sender=={who}", "", require)))

    kernel.each_star(equality_checks, ((_REQ + _SENDER + r"\s*==\s*" + _RHS + _REQ_END, True),
                                       (_REQ + _LHS + r"\s*==\s*" + _SENDER + _REQ_END, True),
                                       (r"\bif\s*\(\s*" + _SENDER + r"\s*!=\s*" + _RHS + r"\s*" + _IF_REVERT, False),
                                       (r"\bif\s*\(\s*" + _LHS + r"\s*!=\s*" + _SENDER + r"\s*" + _IF_REVERT, False)))
    # `require(msg.sender == A || msg.sender == B)`: every disjunct is a sender check against a principal, so the chain guards each
    # of them. One non-sender term (`msg.sender == owner || open`) leaves its branch open: the chain is then no guard at all.

    def either_checks(either: re.Match) -> None:
        whos = [re.sub(r"\s+", "", p.group(1) or p.group(2)) for p in _SENDER_EQ_RE.finditer(either.group(1))]
        if len(whos) == either.group(1).count("||") + 1 and not any(who in _NOT_A_PRINCIPAL for who in whos):
            sites.extend((either.start(), either.end(), f"msg.sender=={who}", "") for who in whos)

    kernel.each(either_checks, _SENDER_OR_CHAIN.finditer(body))
    return sites


def _helper_checks_sender(index: dict[str, list[dict]], name: str, visiting: frozenset) -> bool:
    """Whether the helper `name` is a sender check. A helper this source defines counts only when its own body holds a sender
    check (an empty or no-op helper guards nothing); a helper defined outside this source (inherited) is taken as the library's."""
    if name in visiting:
        return False
    defs = [d for d in index.get(name, []) if d["kind"] == "function"]
    if not defs:
        return True
    # A call may resolve to any overload of the name: every one of them must check the sender. The overloads before the first one
    # already refuted are judged in order. The recursion goes through C `map`, so a level of the helper chain costs two Python
    # frames: a deeper walk would lower the depth followed before RecursionError.
    open_defs = list(takewhile(lambda d: d.get("_sender_check") is not False, defs))
    fresh = [d for d in open_defs if d.get("_sender_check") is None]
    labels = map(_guard_labels, map(itemgetter("body"), fresh), repeat(index), map(_profile_of, fresh), repeat(visiting | {name}))
    return all(map(_keep_sender_check, fresh, labels)) and len(open_defs) == len(defs)


def _keep_sender_check(d: dict, labels: list[tuple[int, int, str]]) -> bool:
    """Cache on the helper `d` whether its body holds a sender check, and return that."""
    checks = d["_sender_check"] = bool(labels)
    return checks


def _guard_labels(body: str, index: dict[str, list[dict]] | None, profile: _Profile,
                   visiting: frozenset = frozenset()) -> list[tuple[int, int, str]]:
    """(pos, end, label) of the sender checks that hold on every path through `body`. A check inside an if, loop or other conditional
    body guards nothing after it; nothing after an unconditional return, revert, throw or `_;` runs. A helper check (_checkOwner(),
    _checkRole(X), hasRole(X, msg.sender), name(msg.sender)) counts only when the source's own helper checks the sender."""
    return [(pos, end, label) for pos, end, label, helper in _guard_sites(body, profile)
            if pos < profile.terminator and not profile.cond[pos]
            and (not helper or index is None or _helper_checks_sender(index, helper, visiting))]


def _unconditional_calls(fn: dict) -> list[tuple[str, int, int]]:
    """(name, offset, offset of its '(') of each same-source call that `fn` makes at a point that always runs; cached on the
    function. Every call site is kept: overloads of one name may be resolved differently at each site (see _targets)."""
    cached = fn.get("_uncalls")
    if cached is None:
        profile = _profile_of(fn)
        cached = fn["_uncalls"] = [
            (m.group(1), m.start(), m.end() - 1) for m in _CALL.finditer(fn["body"])
            if m.group(1) not in _NOT_CALLS and m.start() < profile.terminator and not profile.cond[m.start()]]
    return cached


_PLACEHOLDER = re.compile(r"(?<![\w$])_\s*;")  # a modifier's placeholder: the function body runs there
_MODIFIER_UNIT = 1 << 24  # offsets of one applied modifier's own text; the modifiers of a chain occupy consecutive units before the body
_POST = 1 << 40  # a write after a modifier's `_;`: it runs after the function body, so any guard before the body covers it
_ASSEMBLY_OPEN = re.compile(r"\bassembly\s*(?:\"[^\"]*\"\s*)?\{")
_GUARD_HELPERS = frozenset({"hasRole", "_checkOwner", "_checkRole", "_msgSender", "isOwner"})
_ELEMENTARY_CALL = re.compile(r"(?:u?int\d*|bytes\d*|address|bool|string|byte|u?fixed\d*)\Z")
_ASSIGN = re.compile(r"(?<![=!<>])(?:<<|>>|[-+*/%&|^:])?=(?![=>])")  # `=`, compound assignments and Yul `:=`; not `==`, `!=`, `<=`, `>=`, `=>`
_INCDEC = re.compile(r"\+\+|--")
_DELETE = re.compile(r"\bdelete\s+([A-Za-z_$][\w$]*)")
_PUSH_POP = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)(?:\s*\.\s*[A-Za-z_$][\w$]*|\s*\[[^\[\]\n]{0,160}\])*\s*\.\s*(?:push|pop)\s*\(")
_SSTORE = re.compile(r"(?<![\w$.])sstore\s*\(")
_LHS_TAIL = re.compile(r"([A-Za-z_$][\w$]*)(?:\s*\[[^\[\]]*\]|\s*\.\s*[A-Za-z_$][\w$]*)*\s*$")  # the root of an assigned place
_IDENT_AT = re.compile(r"[A-Za-z_$][\w$]*")
# a declaration: a type, an optional `payable` and array brackets, an optional `storage`/`memory`/`calldata`, then the name, followed
# by `=`, `,`, `;` or `)`. Any identifier can match the type; `_is_type` keeps only real type names.
_DECL = re.compile(r"\b([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?)(?:\s+payable)?"
                   r"(?:\s*\[[^\]\n]{0,40}\])*\s+(memory|storage|calldata)?\s*([A-Za-z_$][\w$]*)(?=\s*(?:=(?![=>])|[,;)]))")
_ELEMENTARY_TYPE = re.compile(r"(?:address|bool|string|bytes\d*|u?int\d*|byte|u?fixed\d*)\Z")
_TYPE_DECL = re.compile(r"\b(?:struct|enum|contract|interface|library|type)\s+([A-Za-z_$][\w$]*)")  # the type names a source declares


def _is_type(name: str, declared: frozenset) -> bool:
    """Whether `name` is a type: an elementary type, an upper-case name (an imported contract or library), or a struct, enum,
    contract or other type the source declares (a lower-case name counts only when the source declares it, D-D)."""
    head = name.split(".")[0]
    return bool(_ELEMENTARY_TYPE.match(name)) or head[:1].isupper() or name in declared or head in declared
_YUL_LET = re.compile(r"\blet\s+([A-Za-z_$][\w$]*(?:\s*,\s*[A-Za-z_$][\w$]*)*)")
_NAME_AT = re.compile(r"[A-Za-z_$][\w$]*")


def _placeholder(body: str) -> int:
    """Offset of a modifier's `_;` placeholder; 0 when it has none, so nothing before it counts as a check (fail closed)."""
    m = _PLACEHOLDER.search(body)
    return m.start() if m else 0


def _chain_key(k: int, n: int, off: int) -> int:
    """Position of offset `off` in the text of applied modifier k of n: the modifiers run in order, all before the body."""
    return (k - n) * _MODIFIER_UNIT + off


def _per_index(fn: dict, key: str, index: dict[str, list[dict]], compute):
    """`compute()` kept on the function per index object: the same function reached through another contract may resolve its names
    differently."""
    entries = fn.setdefault("_per_index", {}).setdefault(key, [])
    value = next((value for held, value in entries if held is index), None)
    if value is None:
        value = compute()
        entries.append((index, value))
    return value


def _modifier_site(name: str, args: str, index: dict[str, list[dict]]) -> tuple[int, str] | None:
    """(offset in the modifier's text, label) of the access check that applied modifier `name` makes, or None. A check counts only
    when it runs before the modifier's `_;`: the code after it runs after the function body (NEW-4). A modifier this source does not
    define is taken as access control at offset 0 when its name says so."""
    defined = [t for t in index.get(name, []) if t["kind"] == "modifier"]
    named = name in _ACCESS_NAMES or (name.startswith("only") and name not in _NON_ACCESS_ONLY)
    label = args.strip() if name == "onlyRole" and args.strip() else name
    if not defined:
        return (0, label) if named else None
    # the body is available: only a check on every path before its `_;` counts, never a sender mention
    best = min((pos for t in defined for ph in (_placeholder(t["body"]),)
                for pos, _, _ in _guard_labels(t["body"], index, _profile_of(t)) if pos < ph), default=None)
    return None if best is None else (best, label)


def _own_guards(fn: dict, index: dict[str, list[dict]]) -> list[tuple[int, int, str]]:
    """(pos, end, label) of the checks fn makes itself: its body's unconditional checks, and its applied access modifiers at their
    place in the modifier run (see _chain_key)."""

    def compute() -> list[tuple[int, int, str]]:
        out = list(_guard_labels(fn["body"], index, _profile_of(fn)))
        n = len(fn["modifiers"])
        out.extend((key, key, site[1]) for k, (name, args) in enumerate(fn["modifiers"])
                   if (site := _modifier_site(name, args, index)) is not None
                   for key in (_chain_key(k, n, site[0]),))
        return out

    return _per_index(fn, "own_guards", index, compute)


def _scope_ends(body: str, offsets: list[int], profile: _Profile) -> list[int]:
    """For each offset, the end of its scope: the `}` that closes the innermost block holding it, the end of the body at top level,
    or, inside a for header, the end of that loop statement."""
    n = len(body)
    events = [(o, 0, o) for o in profile.brace_match]
    events += [(c, 1, o) for o, c in profile.brace_match.items()]
    events += [(d, 2, i) for i, d in enumerate(offsets)]
    events.sort()
    stack: list[int] = []
    holder = [-1] * len(offsets)

    def place(_at: int, kind: int, val: int) -> None:
        if kind == 0:
            stack.append(val)
        elif kind == 1:
            if stack and stack[-1] == val:
                stack.pop()
        else:
            holder[val] = stack[-1] if stack else -1

    kernel.each_star(place, events)
    starts = [span[0] for span in profile.for_spans]

    def end_of(i: int, d: int) -> int:
        end = profile.brace_match[holder[i]] if holder[i] >= 0 else n
        j = bisect.bisect_right(starts, d) - 1
        if j >= 0 and d < profile.for_spans[j][1]:
            end = profile.for_spans[j][2]
        return end

    return [end_of(i, d) for i, d in enumerate(offsets)]


def _scoped_locals(fn: dict) -> dict[str, list[tuple[int, int]]]:
    """name -> [(declared offset, end of its scope)] for the locals of fn that are not storage pointers: parameters and named returns
    (the whole body), Solidity declarations and Yul `let`s, each visible to the end of the block that holds it (NEW-2, NEW-3, NEW-9)."""
    cached = fn.get("_scoped")
    if cached is not None:
        return cached
    body = fn["body"]
    n = len(body)
    scoped: dict[str, list[tuple[int, int]]] = {}

    def declare(name: str, span: tuple[int, int]) -> None:
        scoped.setdefault(name, []).append(span)

    kernel.each(lambda name: declare(name, (-1, n + 1)),
                (name for _, name in chain(fn["params"], fn["returns"]) if name))
    declared = fn.get("types", frozenset())
    decls = [(m.group(3), m.start(3)) for m in _DECL.finditer(body)
             if m.group(2) != "storage" and _is_type(m.group(1), declared)]
    decls.extend((nm.group(0), m.start(1) + nm.start()) for m in _YUL_LET.finditer(body) for nm in _NAME_AT.finditer(m.group(1)))
    ends = _scope_ends(body, [d for _, d in decls], _profile_of(fn))
    kernel.each_star(lambda decl, end: declare(decl[0], (decl[1], end)), zip(decls, ends))
    fn["_scoped"] = scoped
    return scoped


def _is_local(scoped: dict[str, list[tuple[int, int]]], name: str, p: int) -> bool:
    """Whether `name` names a local at offset `p`: some declaration of it is before `p` and its scope has not ended."""
    return any(d < p < e for d, e in scoped.get(name, ()))


def _assigned_roots(body: str, end: int) -> list[tuple[str, int | None]] | None:
    """The (root name, offset) of each place that the assignment operator at `end` writes: one for `x[k].f =`, one per bare
    name of a tuple `(a, b) =`; a declaration is no place. None when the target has no recognisable root (fail closed)."""
    window_start = max(0, end - 200)
    window = body[window_start:end].rstrip()
    if window.endswith(")"):
        open_ = window.rfind("(")
        if open_ < 0:
            return None
        # a slot of two or more words (`bool ok`) is a declaration, not a place
        places = [_LHS_TAIL.search(tokens[0]) for part in window[open_ + 1:-1].split(",") if len(tokens := part.split()) == 1]
        if not all(places):
            return None
        return [(m.group(1), None) for m in places]
    m = _LHS_TAIL.search(window)
    if m is None:
        return None
    return [(m.group(1), window_start + m.start(1))]


def _incdec_root(body: str, m: re.Match) -> str | None:
    """The variable that `++` or `--` changes: the name after a prefix operator, else the place before a postfix one."""
    ahead = _IDENT_AT.match(body, _WS.match(body, m.end()).end())
    if ahead:
        return ahead.group(0)
    before = _LHS_TAIL.search(body[max(0, m.start() - 200):m.start()].rstrip())
    return before.group(1) if before else None


def _direct_writes(fn: dict) -> list[int]:
    """Offsets in fn's own text that write state: assignments, compound assignments and Yul `:=`, `++`, `--`, `delete`, `push`,
    `pop` and `sstore`. A place is not state when a visible local of that name holds it; an assignment whose target has no
    recognisable root counts as a write (fail closed)."""
    cached = fn.get("_writes")
    if cached is None:
        body = fn["body"]
        scoped = _scoped_locals(fn)
        found = [m.start() for m in _ASSIGN.finditer(body)
                 if (roots := _assigned_roots(body, m.start())) is None
                 or any(not _is_local(scoped, name, m.start()) for name, _ in roots)]
        found.extend(m.start() for m in _DELETE.finditer(body) if not _is_local(scoped, m.group(1), m.start()))
        found.extend(m.start() for m in _PUSH_POP.finditer(body) if not _is_local(scoped, m.group(1), m.start()))
        found.extend(m.start() for m in _INCDEC.finditer(body)
                     if (root := _incdec_root(body, m)) is None or not _is_local(scoped, root, m.start()))
        found.extend(m.start() for m in _SSTORE.finditer(body))
        cached = fn["_writes"] = sorted(found)
    return cached


def _own_writes(fn: dict, index: dict[str, list[dict]]) -> list[int]:
    """Positions of the state writes of fn: its own, and those of its applied modifiers, placed in the modifier run before the body
    (before their `_;`) or after the body (after it)."""

    def compute() -> list[int]:
        writes = list(_direct_writes(fn))
        n = len(fn["modifiers"])
        writes.extend(_chain_key(k, n, w) if w < ph else _POST
                      for k, (name, _) in enumerate(fn["modifiers"])
                      for t in index.get(name, []) if t["kind"] == "modifier"
                      for ph in (_placeholder(t["body"]),)
                      for w in _direct_writes(t))
        return writes

    return _per_index(fn, "own_writes", index, compute)


_NO_GUARD = (sys.maxsize, sys.maxsize)


def _candidates(index: dict[str, list[dict]], name: str) -> list[dict]:
    """The same-source functions a call of `name` may resolve to: every overload of that name visible to the contract."""
    return [t for t in index.get(name, []) if t["kind"] == "function"]


_IDENT_ONLY = re.compile(r"[A-Za-z_$][\w$]*")


def _canon(text: str) -> str:
    """A type as solc spells it in a signature: `uint` is `uint256`, `int` is `int256`, `byte` is `bytes1`."""
    return _TYPE_SPELLING_RE.sub(lambda m: _TYPE_SPELLING[m.group(1)], text)


def _arg_types(fn: dict, args: list[str]) -> list[str] | None:
    """The declared type of each argument when every one is a parameter of `fn` that no local of `fn` shadows; None otherwise (a
    literal, an expression, a state variable or a local: the type is not known here, so the call is not resolved)."""
    scoped = _scoped_locals(fn)
    declared = {name: t for t, name in fn["params"] if name}

    def is_parameter(arg: str) -> bool:
        if not _IDENT_ONLY.fullmatch(arg) or arg not in declared or "payable" in declared[arg]:
            return False
        return not any(d >= 0 for d, _ in scoped.get(arg, ()))  # a local of the same name: its type is not the parameter's

    if not all(map(is_parameter, args)):
        return None
    return [_canon(declared[arg]) for arg in args]


def _targets(fn: dict, index: dict[str, list[dict]], name: str, open_: int) -> list[dict]:
    """The same-source functions the call of `name` whose '(' is at `open_` in fn's body may resolve to. When the argument types
    are known and exactly one overload has exactly those parameter types, that overload is the target (solc prefers an exact
    match); otherwise every overload of the name is a possible target, and a call credits a check or an emit only when all of them
    give it."""
    cands = _candidates(index, name)
    if len(cands) < 2:
        return cands
    body = fn["body"]
    close = match_close(body, open_)
    if close < 0:
        return cands
    types = _arg_types(fn, split_top(body[open_ + 1:close]))
    if types is None:
        return cands
    exact = [t for t in cands if [_canon(p) for p, _ in t["params"]] == types]
    return exact if len(exact) == 1 else cands


def _first(fn: dict, index: dict[str, list[dict]], memo: dict) -> tuple[int, int]:
    """(pos, end) of the first check that every run of `fn` certainly executes: its own (see _own_guards), or an unconditional call
    to a same-source function that certainly executes one, placed at the call. _NO_GUARD when there is none."""
    key = ("first", id(fn))
    if key in memo:
        return memo[key]
    memo[key] = _NO_GUARD  # a cycle contributes no guard of its own
    best = min(((pos, end) for pos, end, _ in _own_guards(fn, index)), default=_NO_GUARD)
    # The recursion goes through C `map`, so a level of the call chain costs two Python frames: a deeper walk would lower the
    # call depth the guard analysis can follow before it raises RecursionError. The calls come in offset order, so only the
    # first one that certainly checks can move `best`.
    own = best[0]
    called = next((pos for name, pos, open_ in _unconditional_calls(fn)
                   if pos < own and (targets := _targets(fn, index, name, open_))
                   and sys.maxsize not in map(itemgetter(0), map(_first, targets, repeat(index), repeat(memo)))), None)
    if called is not None:
        best = (called, called + 1)
    memo[key] = best
    return best


def _covered(fn: dict, entered: bool, index: dict[str, list[dict]], memo: dict) -> bool:
    """Whether every write reachable from `fn` comes after a check on its path. `entered` says a check certainly ran before the call
    into `fn`. A write is covered when such a check ran before it: on entry, or earlier in `fn` (see _first). A call passes that state
    on: the callee is entered checked when `entered`, or when a check certainly ran before the call."""
    key = ("covered", id(fn), entered)
    if key in memo:
        return memo[key]
    memo[key] = True  # a re-entry into the same state is judged by the frame that is already judging it
    first = _first(fn, index, memo)[0]
    ok = all(entered or first < w for w in _own_writes(fn, index)) and all(
        all(map(_covered, _targets(fn, index, m.group(1), m.end() - 1), repeat(entered or first < m.start()),
                repeat(index), repeat(memo)))
        for m in _CALL.finditer(fn["body"]) if m.group(1) not in _NOT_CALLS)
    memo[key] = ok
    return ok


def _certain(fn: dict, index: dict[str, list[dict]], memo: dict) -> set[str]:
    """Labels of the checks that certainly run on every path through `fn`: its own, and those of the same-source functions it calls
    unconditionally. A check in a conditional call is not certain (NEW-7)."""
    key = ("certain", id(fn))
    if key in memo:
        return memo[key]
    memo[key] = set()
    labels = {label for _, _, label in _own_guards(fn, index)}
    # a call resolves to one of its targets: only a check every one of them makes is certain
    labels = labels.union(*[set.intersection(*map(_certain, targets, repeat(index), repeat(memo)))
                            for name, _, open_ in _unconditional_calls(fn)
                            if (targets := _targets(fn, index, name, open_))])
    memo[key] = labels
    return labels


def guards(fn: dict, index: dict[str, list[dict]]) -> list[str]:
    """Sorted access-control labels that certainly protect `fn`, or [] when some write `fn` makes is not preceded by a check on its
    path. Access modifiers (onlyRole(X) -> X, onlyOwner, auth, restricted, or a modifier defined in this source that checks the
    sender before its `_;`) and inline checks (_checkOwner, _checkRole(X), hasRole(X, msg.sender), msg.sender == X, allow-list[
    msg.sender]) count when they run on every path. A check after a write guards nothing for that write (write order). A check in a
    same-source callee counts only through an unconditional call. tx.origin never counts; initializer / nonReentrant /
    whenNotPaused / onlyProxy are not access control."""
    memo: dict = {}
    if not _covered(fn, False, index, memo):
        return []
    return sorted(_certain(fn, index, memo))


def _assembly_spans(body: str, profile: _Profile) -> list[tuple[int, int]]:
    """(open, close) offsets of each `assembly { }` block of a body: its calls are EVM opcodes, not functions of this source."""
    return [(open_, profile.brace_match[open_]) for m in _ASSEMBLY_OPEN.finditer(body)
            if (open_ := m.end() - 1) in profile.brace_match]


_SENDER_ACCOUNT = re.compile(r"msg\.sender|_msgSender\s*\(\s*\)")  # an account argument that is the caller


def _helper_exempt(name: str, body: str, open_: int, pairs: dict[int, int], guard_starts: set[int], p: int) -> bool:
    """Whether the call `name(` at `p` is not unverified: it is the check itself (it starts a recognised guard), or it is a guard
    helper whose account is msg.sender (its last argument) or that takes no argument. `hasRole(ROLE, user)` is judged (D-C)."""
    if p in guard_starts:
        return True
    if name not in _GUARD_HELPERS:
        return False
    close = pairs.get(open_)
    if close is None:
        return False
    parts = split_top(body[open_ + 1:close])
    return not parts or _SENDER_ACCOUNT.fullmatch(parts[-1]) is not None


def _unverified_names(body: str, profile: _Profile, limit: int, index: dict[str, list[dict]], declared: frozenset) -> list[str]:
    """Names of the unqualified calls of `body` that start before `limit` and name no function this source defines, no declared
    struct or contract (a constructor, D-D), no builtin, elementary type or upper-case name (a type conversion), and no call inside
    assembly."""
    spans = _assembly_spans(body, profile)
    pairs = _paren_pairs(body)
    guard_starts = {pos for pos, _, _ in _guard_labels(body, index, profile)}

    def unverified(m: re.Match) -> bool:
        p, name = m.start(), m.group(1)
        if name in _NOT_CALLS or _ELEMENTARY_CALL.match(name) or name[0].isupper() or name in declared:
            return False
        if any(t["kind"] == "function" for t in index.get(name, [])) or any(o < p < c for o, c in spans):
            return False
        return not _helper_exempt(name, body, m.end() - 1, pairs, guard_starts, p)

    calls = takewhile(lambda m: m.start() < limit, _CALL.finditer(body))
    return list(dict.fromkeys(m.group(1) for m in calls if unverified(m)))


def unverified_calls(fn: dict, index: dict[str, list[dict]]) -> list[str]:
    """Names of unqualified calls that run before the first check of `fn` (all calls when no check certainly runs) and that name no
    function this source defines. Such a callee is unverified: the check cannot be said to precede its effects. An applied modifier
    the source defines is judged the same way up to its first check or its `_;`, since its calls run before the body. Once an
    earlier applied modifier has checked the sender, the later modifiers are no longer judged. Not counted: builtins, type
    conversions (upper-case names, elementary types, declared struct and contract names), calls inside assembly, a call on
    msg.sender as a receiver, a named guard helper called with no argument or with msg.sender or _msgSender() as its last
    argument, and a one-argument _checkRole(ROLE), which is exempt as a recognised guard on the OpenZeppelin convention since
    that helper checks msg.sender itself (hasRole(msg.sender, ROLE) is judged)."""
    declared = fn.get("types", frozenset())
    names = dict.fromkeys(_unverified_names(fn["body"], _profile_of(fn), _first(fn, index, {})[1], index, declared))

    def judge(modifier: tuple[str, str]) -> bool | None:
        """Add the unverified calls of an applied modifier; True when it checks the sender, so what follows is not judged."""
        name, args = modifier
        kernel.each(judge_body, [t for t in index.get(name, []) if t["kind"] == "modifier"])
        return True if _modifier_site(name, args, index) is not None else None

    def judge_body(t: dict) -> None:
        profile = _profile_of(t)
        ph = _placeholder(t["body"])
        limit = min([ph] + [end for pos, end, _ in _guard_labels(t["body"], index, profile) if pos < ph])
        names.update(dict.fromkeys(_unverified_names(t["body"], profile, limit, index, t.get("types", declared))))

    kernel.first(judge, fn["modifiers"])
    return list(names)


# --------------------------------------------------------------------------------------------------------------------
# Pragma ranges and the known-bug table
# --------------------------------------------------------------------------------------------------------------------

Version = tuple[int, int, int]
INF: Version = (10**9, 0, 0)
# Solidity 0.8.x releases (https://docs.soliditylang.org/en/latest/bugs.html, bugs_by_version.json).
RELEASES: tuple[Version, ...] = tuple((0, 8, patch) for patch in range(0, 38))
# Compiler bugs rated medium or higher in bugs.json that apply to >= 0.8.0 builds, same source. A bug affects introduced <= v < fixed.
# Rows the project rates "low/medium" or lower (SOL-2026-4, SOL-2026-5, SOL-2026-6, SOL-2026-7, SOL-2025-1, ...) are not listed.
# needs: "" always, "optimizer" only with the optimizer on, "via_ir" only with the IR pipeline, "layout_at" only when the source
# uses the `layout at` contract specifier. SOL-2026-1 also needs evmVersion >= cancun (the default of every listed release):
# the evm version is not an input, so it is judged as if it applied.
KNOWN_BUGS: tuple[dict, ...] = (
    {"uid": "SOL-2021-1", "name": "KeccakCaching", "introduced": (0, 0, 0), "fixed": (0, 8, 3), "severity": "medium", "needs": "optimizer"},
    {"uid": "SOL-2022-4", "name": "InlineAssemblyMemorySideEffects", "introduced": (0, 8, 13), "fixed": (0, 8, 15), "severity": "medium", "needs": "optimizer"},
    {"uid": "SOL-2022-6", "name": "AbiReencodingHeadOverflowWithStaticArrayCleanup", "introduced": (0, 5, 8), "fixed": (0, 8, 16), "severity": "medium", "needs": ""},
    {"uid": "SOL-2022-7", "name": "StorageWriteRemovalBeforeConditionalTermination", "introduced": (0, 8, 13), "fixed": (0, 8, 17), "severity": "medium/high", "needs": "optimizer"},
    {"uid": "SOL-2026-1", "name": "TransientStorageClearingHelperCollision", "introduced": (0, 8, 28), "fixed": (0, 8, 34), "severity": "high", "needs": "via_ir"},
    {"uid": "SOL-2026-2", "name": "UnsoundSpillInMutualRecursion", "introduced": (0, 7, 2), "fixed": (0, 8, 36), "severity": "medium", "needs": "via_ir"},
    # a `layout at` specifier too close to the end of storage made the compiler reverse linearizedBaseContracts in place: a miscompilation
    {"uid": "SOL-2026-3", "name": "InheritanceOrderReversalOnStorageEndWarning", "introduced": (0, 8, 29), "fixed": (0, 8, 36), "severity": "medium", "needs": "layout_at"},
)


def quoted(text: str) -> str:
    """`text` repr-quoted when it is a short version-like string, else only its length: a malformed value may be anything."""
    return repr(text) if re.fullmatch(r"[0-9xX\s.*^~<>=|-]{1,64}", text) else f"<{len(text)} characters>"


# Secret-shaped substrings (cloud and VCS tokens, JWTs, 40+ hex digits, user:password in a URL, long mixed alphanumeric runs, a
# quoted 12+ word phrase) are never echoed; the A26 tools apply the same rule (tests keep the two copies identical).
SECRET_SHAPES = re.compile(
    r"(?:AKIA|ASIA)[0-9A-Z]{12,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bgithub_pat_\w{16,}|\bxox[abprs]-[\w-]{8,}|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bAIza[\w-]{20,}|\beyJ[\w-]{8,}\.[\w-]{8,}|(?:0x)?[0-9a-fA-F]{40,}|://[^\s/?#]*@"
    r"|(?<![A-Za-z0-9+/=_-])(?=[A-Za-z0-9+/=_-]*\d)[A-Za-z0-9+/=_-]{32,}|(['\"])(?:[a-z]{3,8} ){11,}[a-z]{3,8}\1")


def redact(text: str) -> str:
    """Message text with secret-shaped substrings replaced by their length, any single token over 80 characters clipped and
    the whole capped at 360 characters, so no credential and no oversized identifier reaches a finding."""
    text = SECRET_SHAPES.sub(lambda m: f"<redacted {len(m.group(0))} chars>", text)
    text = re.sub(r"\S{81,}", lambda m: m.group(0)[:72] + "...", text)
    return text if len(text) <= 360 else text[:357] + "..."


_VER = re.compile(r"(\d+)(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?$")


def parse_version(text: str) -> Version:
    """Strict X.Y.Z; ValueError otherwise."""
    m = re.fullmatch(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", text.strip())
    if not m:
        raise ValueError(f"not a X.Y.Z version: {quoted(text)}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _partial(text: str) -> tuple[Version, Version]:
    """Interval [lo, hi) of a possibly partial version: 0.8.28 -> [0.8.28, 0.8.29), 0.8 / 0.8.x -> [0.8.0, 0.9.0)."""
    t = text.strip()
    if t in ("*", "x", "X", ""):
        return (0, 0, 0), INF
    m = _VER.match(t)
    if not m:
        raise ValueError(f"bad version {quoted(text)}")
    major = int(m.group(1))
    minor, patch = m.group(2), m.group(3)
    if minor is None or minor in "xX*":
        return (major, 0, 0), (major + 1, 0, 0)
    if patch is None or patch in "xX*":
        return (major, int(minor), 0), (major, int(minor) + 1, 0)
    return (major, int(minor), int(patch)), (major, int(minor), int(patch) + 1)


def _prefix_upper(body: str, levels: int) -> Version:
    """Exclusive upper bound of the first `levels` components of `body`; a wildcard component ends the prefix (0.x is 0)."""
    components = takewhile(lambda part: part not in ("x", "X", "*"), body.split(".")[:levels])
    numbers = list(map(int, components))
    if not numbers:
        return INF
    numbers[-1] += 1
    major, minor, patch = (numbers + [0, 0, 0])[:3]
    return major, minor, patch


def _comparator(token: str) -> tuple[Version, Version]:
    """Interval of one comparator, as the Solidity compiler reads it (liblangutil/SemVerHandler.cpp): `~V` keeps the first two
    components (one when V has one), `^V` keeps the first two when the major is 0 and V has at least two components, else the
    major only; so ^0.8.20 is >=0.8.20 <0.9.0, ^0.0.3 is >=0.0.3 <0.1.0 (not <0.0.4 as in npm) and ^0 is <1.0.0."""
    op = next((op for op in (">=", "<=", "^", "~", ">", "<", "=") if token.startswith(op)), None)
    if op is None:
        return _partial(token)
    body = token[len(op):]
    lo, hi = _partial(body)
    if op == ">=":
        return lo, INF
    if op == "<=":
        return (0, 0, 0), hi
    if op == ">":
        return hi, INF
    if op == "<":
        return (0, 0, 0), lo
    if op == "=":
        return lo, hi
    parts = body.split(".")
    if op == "~":
        return lo, _prefix_upper(body, 2 if len(parts) >= 2 else 1)
    return lo, _prefix_upper(body, 2 if parts[0] == "0" and len(parts) != 1 else 1)


def _or_group(part: str, expr: str) -> tuple[Version, Version] | None:
    """[lo, hi) of one `||` alternative of `expr`, None when it admits nothing."""
    part = re.sub(r"(\s*)(\d[\w.*]*)\s+-\s+(\d[\w.*]*)", lambda m: f">={m.group(2)} <={m.group(3)}", part.strip())
    tokens = re.findall(r"(?:[<>]=?|[=^~])?\s*[\dxX*][\w.*]*", part)
    if not tokens or re.sub(r"(?:[<>]=?|[=^~])?\s*[\dxX*][\w.*]*", "", part).strip():
        raise ValueError(f"cannot parse version expression {quoted(expr)}")
    bounds = [_comparator(re.sub(r"\s+", "", token)) for token in tokens]
    lo = max([(0, 0, 0), *(low for low, _ in bounds)])
    hi = min([INF, *(high for _, high in bounds)])
    return (lo, hi) if lo < hi else None


def parse_range(expr: str) -> list[tuple[Version, Version]]:
    """OR-groups of a `pragma solidity` expression as non-empty [lo, hi) intervals; ValueError on bad syntax."""
    text = expr.strip()
    if not text or len(text) > 64:
        raise ValueError("empty or over-long version expression")
    return [group for part in text.split("||") if (group := _or_group(part, expr))]


def admitted_releases(groups: list[tuple[Version, Version]]) -> list[Version]:
    return [v for v in RELEASES if any(lo <= v < hi for lo, hi in groups)]


def _fmt(v: Version) -> str:
    return f"{v[0]}.{v[1]}.{v[2]}"


def pragma_findings(expr: str, *, min_version: Version, floating_severity: str, via_ir: bool, optimizer: bool, layout_at: bool = False) -> dict:
    """Policy review of one pragma expression.

    Returns {'pinned': bool, 'floating': bool, 'admits_below_min': bool, 'lowest': 'X.Y.Z' | '', 'buggy': [bug names],
    'findings': [{id, severity, summary}]}. Pinned = exactly one version admitted (one interval of width one patch).
    Known bugs are judged against the 0.8.x release list only and only for the features the build uses (optimizer, via_ir,
    `layout at`); a pinned buggy version is major, a range that merely admits a buggy version is minor."""
    groups = parse_range(expr)
    pinned = len(groups) >= 1 and all(hi == (lo[0], lo[1], lo[2] + 1) for lo, hi in groups) and len({lo for lo, _ in groups}) == 1
    findings: list[dict] = []
    if not groups:
        return {"pinned": False, "floating": False, "admits_below_min": False, "lowest": "", "buggy": [],
                "findings": [{"id": "PRAGMA-EMPTY-RANGE", "severity": "major", "summary": f"`{expr}` admits no version"}]}
    lowest = min(lo for lo, _ in groups)
    admits_below = any(lo < min_version for lo, _ in groups)
    if not pinned:
        findings.append({"id": "PRAGMA-NOT-PINNED", "severity": floating_severity,
                         "summary": f"`{expr}` is a range, not one exact compiler version: builds are not reproducible across compilers"})
    if admits_below:
        findings.append({"id": "PRAGMA-BELOW-MIN", "severity": "major",
                         "summary": f"`{expr}` admits versions below the policy minimum {_fmt(min_version)} (lowest bound {_fmt(lowest)})"})
    releases = admitted_releases(groups)
    enabled = {"": True, "optimizer": optimizer, "via_ir": via_ir, "layout_at": layout_at}
    hit = [{**bug, "affected": affected} for bug in KNOWN_BUGS
           if enabled[bug["needs"]] and (affected := [v for v in releases if bug["introduced"] <= v < bug["fixed"]])]
    if hit:
        listed = "; ".join(f"{bug['name']} ({bug['uid']}, {bug['severity']}, fixed in {_fmt(bug['fixed'])})" for bug in hit[:4])
        more = f" and {len(hit) - 4} more" if len(hit) > 4 else ""
        findings.append({"id": "PRAGMA-KNOWN-BUG", "severity": "major" if pinned else "minor",
                         "summary": f"`{expr}` admits versions affected by {len(hit)} compiler bug(s): {listed}{more}"})
    if not releases and not admits_below:
        findings.append({"id": "PRAGMA-UNKNOWN-VERSION", "severity": "info",
                         "summary": f"`{expr}` admits no known 0.8.x release; compiler bugs could not be checked"})
    return {"pinned": pinned, "floating": not pinned, "admits_below_min": admits_below, "lowest": _fmt(lowest),
            "buggy": sorted(bug["name"] for bug in hit), "findings": findings}


# --------------------------------------------------------------------------------------------------------------------
# Lint
# --------------------------------------------------------------------------------------------------------------------

_PRAGMA_KEYWORD = re.compile(r"\bpragma\s+solidity\s*")
_LOW_LEVEL = re.compile(r"\.(call|delegatecall|staticcall|send)\s*(?:\{[^}]{0,400}\})?\s*\(")
_LAYOUT_AT = re.compile(r"\blayout\s+at\b")


def _pragma_directives(clean: str) -> list[tuple[int, str]]:
    """(offset, text) of each `pragma solidity <text>;` directive in the stripped source, in order. Linear in the source size:
    each directive's terminating ';' is found once and the next search resumes after it, so the scanned spans never overlap.
    A keyword with no ';' after it ends the scan, because no later keyword can have one either: that tail is one unterminated
    pragma, which is not a directive (a text over the length bound of a terminated one is still reported as INVALID)."""

    def directive(pos: int) -> tuple[tuple[int, str], int] | None:
        keyword = _PRAGMA_KEYWORD.search(clean, pos)
        if keyword is None:
            return None
        end = clean.find(";", keyword.end())
        return None if end < 0 else ((keyword.start(), clean[keyword.end():end]), end + 1)

    return list(_resume(directive, 0))


_CONTROL_HEAD = re.compile(r"\s*(?:else\b|(?:if|for|while)\s*\()")


def _nest(tokens: Iterable[re.Match], opener: str) -> tuple[dict[int, int], dict[int, int]]:
    """By one stack pass over bracket tokens: every opening offset mapped to the offset of the bracket that encloses it (-1 for
    none), in source order, and every bracket that closes mapped to its closing offset."""
    parent: dict[int, int] = {}
    close: dict[int, int] = {}
    stack: list[int] = []

    def bracket(m: re.Match) -> None:
        if m.group() == opener:
            parent[m.start()] = stack[-1] if stack else -1
            stack.append(m.start())
        elif stack:
            close[stack.pop()] = m.start()

    kernel.each(bracket, tokens)
    return parent, close


def _paren_pairs(clean: str) -> dict[int, int]:
    """Offset of each '(' mapped to its ')', by one stack pass; a bracket that never closes has no entry."""
    return _nest(re.finditer(r"[()]", clean), "(")[1]


class _CallSites:
    """The statement context of every low-level call in one source. A call's statement starts after the nearest `{`, `}` or `;`
    that is outside parentheses before it: the semicolons of a for header do not end a statement (NEW-6). Found by binary search
    over the sorted separators, so each test costs O(log n) however long the statement."""

    def __init__(self, clean: str):
        self.clean = clean
        # every '(' with the '(' that encloses it, and with its ')'
        self.parent, self.paren = _nest(re.finditer(r"[()]", clean), "(")
        self.opens_all = list(self.parent)
        expression = self._expression_braces()  # a brace inside a matched parenthesis is part of an expression, not a block
        tokens = [m for m in re.finditer(r"[(){};]", clean) if m.start() not in expression]
        # a brace ends any open parenthesis, so an unmatched '(' cannot merge the statements after it
        depths = accumulate(tokens, lambda depth, m: 0 if m.group() in "{}" else _paren_depth(depth, m.group()), initial=0)
        self.seps = [m.start() for m, depth in zip(tokens, islice(depths, 1, None))
                     if m.group() in "{}" or (m.group() == ";" and depth == 0)]
        self.keywords = [m.start() for m in re.finditer(r"\b(?:require|assert|if|return)\b", clean)]
        self.assigns = [m.start() for m in re.finditer(r"(?<![=!<>])=(?![=>])", clean)]
        # the block structure: each matched '{' with its '}', and each '{' with the '{' that encloses it
        blocks = (m for m in re.finditer(r"[{}]", clean) if m.start() not in expression)
        self.enclosing, self.brace_close = _nest(blocks, "{")
        self.opens = sorted(self.brace_close)
        self.lowlevel = [m.start() for m in _LOW_LEVEL.finditer(clean)]
        self._verdicts: dict[int, bool] | None = None
        self._uses: dict[str, list[int]] | None = None
        self._index_coverage()
        # the check heads: require/assert/if with the offset of their '(', and return; sorted, so a flag read finds its
        # statement's heads by binary search
        self.heads: list[tuple[int, str, int]] = [
            (m.start(), m.group(1) or "return", m.end() - 1 if m.group(1) else -1)
            for m in _CHECK_HEAD.finditer(clean)]
        self._head_starts = [h[0] for h in self.heads]

    def _expression_braces(self) -> set[int]:
        """The '{' and '}' offsets that sit inside a matched parenthesis: part of an expression such as the struct literal in
        S({a: 1}), so they open no block and end no statement."""
        events = sorted([(o, 1) for o in self.paren] + [(c, -1) for c in self.paren.values()])
        at = [o for o, _ in events]
        depth_before = list(accumulate((step for _, step in events), initial=0))
        return {m.start() for m in re.finditer(r"[{}]", self.clean) if depth_before[bisect.bisect_left(at, m.start())] > 0}

    def _scope_close(self, pos: int) -> int:
        """Offset of the '}' closing the innermost block that holds `pos`: the scope of a local bound there (the end of the source
        when none holds it)."""
        i = bisect.bisect_left(self.opens, pos) - 1
        o = self.opens[i] if i >= 0 else -1
        o = next(o for o in _outward(o, self.enclosing) if o < 0 or self.brace_close.get(o, -1) >= pos)
        return self.brace_close[o] if o >= 0 else len(self.clean)

    def _branch_end(self, i: int) -> int:
        """Offset just past the statement or block that starts at `i`."""
        clean = self.clean
        if clean[i:i + 1] == "{":
            return self.brace_close.get(i, len(clean) - 1) + 1
        k = clean.find(";", i)
        return len(clean) if k < 0 else k + 1

    def _branch_exits(self, i: int) -> bool:
        """Whether the statement or block that starts at `i` leaves the call: a revert, return or throw that is one of its top-level
        statements (a brace-less branch is that statement). A statement inside a nested if or block is not reached on every path."""
        clean = self.clean
        j = _WS.match(clean, i).end()
        if clean[j:j + 1] == "{":
            close = self.brace_close.get(j)
            return close is not None and self._block_exits(j + 1, close)
        return _REVERT_OR_RETURN.match(clean, j) is not None

    def _block_exits(self, start: int, end: int) -> bool:
        """Whether one statement directly in the block [start, end) is a revert, return or throw. Nested blocks are jumped over whole:
        the statements inside an if or a loop are not reached on every path of the branch."""
        clean = self.clean

        def statement(state: tuple[int, int]) -> tuple[int, int] | kernel.Land[bool]:
            k, stmt = state  # the next separator to read, and where its statement starts
            if not (k < len(self.seps) and self.seps[k] < end):
                return kernel.Land(False)
            q = self.seps[k]
            if clean[q] == "{":
                close = self.brace_close.get(q)
                if close is None:
                    return kernel.Land(False)
                return bisect.bisect_left(self.seps, close + 1), close + 1
            if clean[q] == ";":
                head = _WS.match(clean, stmt).end()
                if head < q and _REVERT_OR_RETURN.match(clean, head) is not None:
                    return kernel.Land(True)
            return k + 1, q + 1

        return kernel.drive(statement, (bisect.bisect_left(self.seps, start), start))

    def _is_check_read(self, flag: str, p: int) -> bool:
        """Whether the read of `flag` at `p` checks the call that bound it: a require or assert condition that tests the flag, a
        return expression, or an if whose condition is exactly the flag or its negation and whose failure path reverts or returns
        (D-B). A read that only stores, logs or assigns the flag, or sits in the message of a require, is not a check."""
        i = bisect.bisect_left(self.seps, p)
        s = self.seps[i - 1] + 1 if i else 0
        # the heads of this statement that start before the read
        heads = takewhile(lambda head: head[0] < p,
                          (self.heads[k] for k in range(bisect.bisect_left(self._head_starts, s), len(self.heads))))
        return any(self._head_checks(flag, p, kind, open_) for _, kind, open_ in heads)

    def _head_checks(self, flag: str, p: int, kind: str, open_: int) -> bool:
        """Whether the check head `kind` of the statement holding the read of `flag` at `p` makes that read a check."""
        clean = self.clean
        if kind == "return":
            return True  # a return expression before the read in this statement
        if open_ >= p:
            return False  # the head's parenthesis opens after the read: the read is not in it
        close = self.paren.get(open_)
        if close is None or close <= p:
            return False  # the read is not in this condition
        if kind != "if":
            return self._requires_flag(flag, open_, close, p)  # in the condition of a require or assert that tests the flag
        cond = clean[open_ + 1:close].strip()
        then_start = _WS.match(clean, close + 1).end()
        escaped = re.escape(flag)
        if re.fullmatch(r"!\s*\(?\s*" + escaped + r"\s*\)?", cond):
            return self._branch_exits(then_start)  # `if (!ok) revert ...`: the then-branch is the failure path
        if re.fullmatch(r"\(?\s*" + escaped + r"\s*\)?", cond):
            else_at = _WS.match(clean, self._branch_end(then_start)).end()
            # `if (ok) ... else revert ...`: the else-branch is the failure path
            return bool(re.match(r"else\b", clean[else_at:else_at + 5])) and self._branch_exits(else_at + 4)
        return False

    def _requires_flag(self, flag: str, open_: int, close: int, p: int) -> bool:
        """Whether the read at `p` is in the condition of the require or assert whose '(' is at `open_`, and that condition tests
        `flag`: the flag is one conjunct of its top-level `&&` chain, enclosing parentheses removed (`ok`, `(ok)`, `(ok && x)`,
        `ok == true`, `ok != false`). The first top-level argument is the condition; a message argument (`require(x, ok ? "a" : "b")`)
        and a disjunct (`x || ok`) do not test the flag."""
        clean = self.clean
        tokens = re.compile(r"[()\[\]{},]").finditer(clean, open_ + 1, close)
        end = next((m.start() for depth, m in _nesting(tokens) if depth == 0 and m.group() == ","), close)
        if p >= end:
            return False
        conjunct = re.compile(r"\(*\s*" + re.escape(flag) + r"\s*(?:(?:==\s*true|!=\s*false)\s*)?\)*")
        return any(conjunct.fullmatch(part) for part in _conjuncts(clean[open_ + 1:end]))

    def _is_tuple_target(self, p: int) -> bool:
        """Whether the name at `p` is a slot of a tuple assignment target, `(x, name) = ...`: the nearest '(' around it, in its
        statement, closes before an assignment operator (a comparison does not count)."""
        clean = self.clean
        i = bisect.bisect_left(self.seps, p)
        s = self.seps[i - 1] + 1 if i else 0
        k = bisect.bisect_left(self.opens_all, p) - 1  # the nearest '(' before the name
        o = self.opens_all[k] if k >= 0 else -1
        # the '(' of the name's statement, innermost first, up to the first that encloses the name (or never closes)
        around = next((o for o in takewhile(lambda o: o >= s, _outward(o, self.parent))
                       if (close := self.paren.get(o)) is None or close > p), None)
        close = None if around is None else self.paren.get(around)
        return close is not None and _ASSIGN_AFTER.match(clean, close + 1) is not None

    def _index_coverage(self) -> None:
        """Conditional bodies (if, else, for, while, catch) as (start, end) spans, nested or disjoint, with each span's parent, and
        the offsets of every exit (return, revert, throw, break, continue, a modifier's `_;`). Built once per source."""
        clean, n = self.clean, len(self.clean)

        def conditional_body(m: re.Match) -> tuple[int, int] | None:
            keyword = m.group(0)
            if keyword == "else":
                start = _WS.match(clean, m.end()).end()
            elif keyword == "catch":
                start = clean.find("{", m.end())
                if start < 0:
                    return None
            else:
                k = _WS.match(clean, m.end()).end()
                close = self.paren.get(k) if clean[k:k + 1] == "(" else None
                if close is None:
                    return None
                start = _WS.match(clean, close + 1).end()
            if start >= n:
                return None
            if clean[start:start + 1] == "{":
                end = self.brace_close.get(start, n - 1) + 1
            elif _COND_HEAD.match(clean, start):
                end = self._scope_close(start)  # a brace-less control statement: its body is taken to the end of its block
            else:
                end = self._branch_end(start)
            return start, end

        raw = [span for m in _COND_HEAD.finditer(clean) if (span := conditional_body(m))]
        raw.sort(key=lambda span: (span[0], -span[1]))
        self._spans = raw
        self._span_starts = [s for s, _ in raw]
        self._span_parent: list[int] = []
        # a span's parent is the innermost span around the previous one that is still open where this one starts
        kernel.each(lambda s: self._span_parent.append(self._open_span(len(self._span_parent) - 1, s)), self._span_starts)
        self._exits = [m.start() for m in _EXIT.finditer(clean)]

    def _open_span(self, i: int, p: int) -> int:
        """The first of span `i` and the spans around it that ends after offset `p`, or -1 when none does."""
        return next(i for i in _outward(i, self._span_parent) if i < 0 or self._spans[i][1] > p)

    def _innermost_span(self, p: int) -> int:
        """Index of the innermost conditional span holding offset `p`, or -1 when none does."""
        return self._open_span(bisect.bisect_right(self._span_starts, p) - 1, p)

    def _covers(self, pos: int, p: int) -> bool:
        """Whether the check at `p` lies on every path that continues after the call at `pos`: the innermost conditional body holding
        `p` also holds the call (a check in an `if` the call does not sit in is skipped on some path), and no return, revert, throw,
        break, continue or `_;` lies between the call and the check outside the check's own statement."""
        i = self._innermost_span(p)
        if i >= 0 and not self._spans[i][0] <= pos < self._spans[i][1]:
            return False
        k = bisect.bisect_left(self.seps, p)
        stmt = self.seps[k - 1] + 1 if k else 0
        j = bisect.bisect_right(self._exits, pos)
        return not (j < len(self._exits) and self._exits[j] < stmt)

    def _first_check(self, pos: int, flag: str, limit: int) -> int | None:
        """Offset of the first read of `flag` after the call at `pos`, before `limit` (the end of its scope), that checks the call on
        every path that continues after it (see _covers). A read that only stores, logs or tests something else is passed over
        (`emit E(ok); require(ok);` checks the call). None when the name is reassigned or redeclared before any covering check reads
        it, or when the scope holds no covering check (D-A)."""
        clean = self.clean
        uses = self.name_uses().get(flag, [])  # sorted offsets of the whole-identifier uses of the flag, indexed once per source
        later = (uses[i] for i in range(bisect.bisect_right(uses, pos), len(uses)))

        def judge(p: int) -> int | None:
            if _ASSIGN_AFTER.match(clean, p + len(flag)) or self._is_tuple_target(p) or _DECL_BEFORE.search(clean, max(0, p - 64), p):
                return -1  # the name is overwritten or redeclared before a check reads it
            return p if self._is_check_read(flag, p) and self._covers(pos, p) else None

        found = kernel.first(judge, takewhile(lambda p: p + len(flag) <= limit, later))
        return None if found == -1 else found

    def name_uses(self) -> dict[str, list[int]]:
        """Offsets of every identifier token of the source, by name; built on first use, one pass."""
        if self._uses is None:
            self._uses = _identifier_positions(self.clean)
        return self._uses

    def _after_heads(self, start: int, pos: int) -> int | None:
        """Where the statement of the call at `pos` starts once its leading control heads are skipped; None when the call sits
        in the condition of one of them."""
        clean = self.clean

        def skip(s: int) -> int | kernel.Land[int | None]:
            head = _CONTROL_HEAD.match(clean, s, pos)
            if head is None:
                return kernel.Land(s)
            if not head.group(0).endswith("("):
                return head.end()
            close = self.paren.get(head.end() - 1)
            return kernel.Land(None) if close is None or close >= pos else close + 1

        return kernel.drive(skip, start)

    def _judged(self, pos: int, nearest_unchecked: int | None) -> bool:
        """Whether the low-level call at `pos` is tested: within its statement before the call, a require, assert, if or return
        appears, or the call sits in the condition of an if, for or while; or its success flag is bound and a check of that flag
        (see _first_check) comes before `nearest_unchecked`, the earliest unchecked low-level call after `pos`. A check after an
        unchecked call does not count for the earlier call. A bare body (`if (c) a.call(...)`) is not a test: the leading control
        heads of the statement are skipped first."""
        clean = self.clean
        i = bisect.bisect_left(self.seps, pos)
        s = self._after_heads(self.seps[i - 1] + 1 if i else 0, pos)
        if s is None:
            return True  # the call is inside a head's condition
        k = bisect.bisect_left(self.keywords, s)
        if k < len(self.keywords) and self.keywords[k] < pos:
            return True
        j = bisect.bisect_left(self.assigns, pos) - 1
        if j >= 0 and self.assigns[j] >= s:
            lhs = clean[max(s, self.assigns[j] - _BINDING_CAP):self.assigns[j]]
            limit = self._scope_close(pos)
            return any((p := self._first_check(pos, flag, limit)) is not None and (nearest_unchecked is None or nearest_unchecked > p)
                       for flag in _bound_flags(lhs))
        return False

    def verdicts(self) -> dict[int, bool]:
        """Whether each low-level call is checked, keyed by its offset. Calls are judged last to first, so a later call's verdict is
        known when an earlier one is judged: a check of a call's flag counts only when no unchecked low-level call lies between the
        call and that check. Independent calls that are each checked by a later test are all checked; a flag checked only after a
        later call that is itself unchecked is not (D-A)."""
        if self._verdicts is None:
            verdict: dict[int, bool] = {}

            def judge(nearest: int | None, pos: int) -> int | None:
                """`nearest`: the earliest unchecked call judged so far, which lies after the calls still to judge."""
                verdict[pos] = self._judged(pos, nearest)
                return nearest if verdict[pos] else pos

            reduce(judge, reversed(self.lowlevel), None)
            self._verdicts = verdict
        return self._verdicts



_ASM_DELEGATECALL = re.compile(r"(?<![\w$.])delegatecall\s*\(")  # inline assembly: `delegatecall(gas(), target, ...)`
_ORIGIN = re.compile(r"\btx\s*\.\s*origin\b")
_OPERAND = r"(?:address\s*\([^()]*\)|0[xX][0-9a-fA-F]*|\d+|[A-Za-z_$][\w$.]*(?:\s*\(\s*\))?)"
_OPERAND_AFTER = re.compile(r"\s*[!=]=\s*(" + _OPERAND + r")")
_OPERAND_BEFORE = re.compile(r"(" + _OPERAND + r")\s*[!=]=\s*$")


def _is_principal(operand: str) -> bool:
    """A named account or role getter: not a literal and not an address(...) cast such as address(0)."""
    return bool(re.match(r"[A-Za-z_$]", operand)) and not operand.startswith("address")


def _compared_with_principal(clean: str, start: int, end: int) -> bool:
    """clean[start:end] is compared with `==` or `!=` to a named principal on either side."""
    after = _OPERAND_AFTER.match(clean, end)
    if after and _is_principal(after.group(1)):
        return True
    window = clean[max(0, start - 96):start].rstrip()
    before = _OPERAND_BEFORE.search(window) if window.endswith(("==", "!=")) else None  # most windows are not comparisons: skip the search
    return bool(before and _is_principal(before.group(1)))


def _alias_scope(function_at, name: str, pos: int) -> tuple[int, int] | None:
    """The source span in which the local `name` that holds tx.origin at `pos` is visible: from its declaration to the end of its
    block. None when `name` is no local of the function around `pos` (a state variable or an unknown name): every use counts."""
    fn = function_at(pos)
    if fn is None:
        return None
    lo = fn["body_span"][0]
    spans = [(d, e) for d, e in _scoped_locals(fn).get(name, ()) if d < pos - lo < e]
    if not spans:
        return None
    d, e = max(spans)  # the innermost declaration that holds `pos`
    return lo + d, lo + e


def _origin_is_authorization(clean: str, origin: re.Match, positions: dict[str, list[int]], compared: dict[str, list[int]],
                             function_at) -> bool:
    """tx.origin compared with a principal, directly or through a local name that holds it (`address o = tx.origin;` then
    `require(o == owner)`). Only the uses of that name inside its scope count: a same-named variable of another function is a
    different variable. `positions` is the one-pass index of identifier offsets; `compared` caches, per name, the sorted offsets of
    its uses that are compared with a principal, so each name's uses are judged once and each scope is one binary search."""
    if _compared_with_principal(clean, origin.start(), origin.end()):
        return True
    assigned = re.search(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=\s*$", clean[max(0, origin.start() - 64):origin.start()])
    if not assigned:
        return False
    name = assigned.group(1)
    if name not in compared:
        compared[name] = sorted(use for use in positions.get(name, ()) if _compared_with_principal(clean, use, use + len(name)))
    hits = compared[name]
    scope = _alias_scope(function_at, name, origin.start())
    if scope is None:
        return bool(hits)
    i = bisect.bisect_right(hits, scope[0])  # the first compared use after the declaration
    return i < len(hits) and hits[i] < scope[1]


_BINDING_CAP = 256  # characters before the `=` of a call's binding that are read for the bound flag: a longer target is cut short
_ASSIGN_AFTER = re.compile(r"\s*(?:<<|>>|[-+*/%&|^])?=(?![=>])")  # a write to the name: `ok = `, `ok += `; not `ok == `
_DECL_BEFORE = re.compile(r"\b(?:bool|address|string|bytes\d*|u?int\d*|byte|[A-Z]\w*)\s+(?:(?:memory|storage|calldata)\s+)?\Z")
_REVERT_OR_RETURN = re.compile(r"(?:revert|return|throw)\b")
_CHECK_HEAD = re.compile(r"\b(?:(require|assert|if)\s*\(|(return)\b)")  # a check head: its keyword and '(' (or a return)
_COND_HEAD = re.compile(r"\b(?:if|for|while|catch)\b|\belse\b")  # a head whose body may not run: its body is a conditional span
_EXIT = re.compile(r"\b(?:return|revert|throw|break|continue)\b|(?<![\w$])_\s*;")  # a statement that leaves or skips the code after it


def _wrapped(text: str) -> bool:
    """Whether `text` is one parenthesised group: its first '(' closes at its last character, `(ok && x)` but not `(a) && (b)`."""
    if not (text.startswith("(") and text.endswith(")")):
        return False
    closes = (m.start() for depth, m in _nesting(re.finditer(r"[()]", text)) if depth == 0)
    return next(closes, -1) == len(text) - 1


def _conjuncts(text: str) -> list[str]:
    """The `&&` conjuncts of a condition, flattened: a parenthesised group is opened whether it encloses the whole condition or one
    conjunct, so `((ok && x))` and `allowed && (ok && x)` both yield `ok` and `x`. A top-level `||` or `!` keeps its operand whole,
    and a group holding a top-level `||` is never split at `&&`: `(skipCheck || allowed && ok)` requires nothing."""
    text = text.strip()
    if _wrapped(text):
        return _conjuncts(text[1:-1])
    if len(_slots(text, "||")) > 1:  # `a || b && c` is `a || (b && c)`, so no conjunct of it is required
        return [text]
    return [conjunct for part in map(str.strip, _slots(text, "&&"))
            for conjunct in (_conjuncts(part) if _wrapped(part) else [part])]


def _bound_flags(lhs: str) -> list[str]:
    """The success flags a low-level call's binding names: `bool ok` in `(bool ok, ) =`, the first slot of a tuple otherwise (`ok`
    in `(ok, data) =` for a variable declared earlier: a low-level call returns its success first), or the bare name in `ok =`.
    An empty first slot names no flag."""
    lhs = lhs.strip()
    tuple_form = lhs.startswith("(") and lhs.endswith(")")
    if tuple_form:
        lhs = lhs[1:-1]

    def flag_of(i: int, part: str) -> str | None:
        part = part.strip()
        tokens = re.findall(_IDENT, part)
        if len(tokens) >= 2 and tokens[0] == "bool":
            return tokens[-1]
        return part if tuple_form and i == 0 and len(tokens) == 1 and re.fullmatch(_IDENT, part) else None

    flags = [flag for i, part in enumerate(_slots(lhs)) if (flag := flag_of(i, part))]
    if not tuple_form and not flags and re.fullmatch(_IDENT, lhs.strip()):
        flags.append(lhs.strip())
    return flags


def _exposed_ids(contracts: list[dict]) -> set[int]:
    """id() of every function that a public or external entry point without access control reaches, in any contract that
    can see it: its body can run for an arbitrary caller."""
    return {id(fn) for contract in contracts
            for index in (visible_index(contract, contracts),)
            for entry in contract["functions"]
            if entry["kind"] in ENTRY_KINDS and entry["visibility"] in ("public", "external") and entry["has_body"]
            and not guards(entry, index)
            for fn in _reachable(entry, index)}


_IDENT_TOKEN = re.compile(r"(?<![\w$.])[A-Za-z_$][\w$]*")


def _identifier_positions(clean: str) -> dict[str, list[int]]:
    """Offsets of every identifier token of the stripped source, by name, from one pass."""
    out: dict[str, list[int]] = {}
    kernel.each(lambda m: out.setdefault(m.group(0), []).append(m.start()), _IDENT_TOKEN.finditer(clean))
    return out


def _function_lookup(contracts: list[dict]):
    """A function(offset) -> the function or modifier whose body contains the offset, or None. Bodies do not overlap, so one
    binary search over their start offsets answers each query (a file with many call sites must not rescan its functions)."""
    bodies = sorted(((fn["body_span"][0], fn["body_span"][1], fn) for c in contracts for fn in c["functions"] if fn["has_body"]),
                    key=lambda item: item[0])
    starts = [item[0] for item in bodies]

    def lookup(pos: int) -> dict | None:
        i = bisect.bisect_right(starts, pos) - 1
        return bodies[i][2] if i >= 0 and pos < bodies[i][1] else None

    return lookup


def lint_source(rel: str, raw: str) -> list[dict]:
    """Findings {id, severity, summary, location} for one Solidity file. Pragma findings are the pragma_policy findings."""
    clean = strip_source(raw)
    out: list[dict] = []

    def add(rule: str, severity: str, summary: str, pos: int) -> None:
        out.append({"id": rule, "severity": severity, "summary": redact(summary), "location": f"{rel}:{line_of(clean, pos)}"})

    pragmas = _pragma_directives(clean)
    uses_layout_at = bool(_LAYOUT_AT.search(clean))
    if not pragmas and _DECL_HEAD.search(clean):
        add("SOL-PRAGMA-MISSING", "minor", "no `pragma solidity` directive: the compiler version is unconstrained", 0)
    def review_pragma(start: int, expr: str) -> None:
        try:
            review = pragma_findings(expr, min_version=(0, 8, 0), floating_severity="minor", via_ir=False, optimizer=True,
                                     layout_at=uses_layout_at)
        except ValueError as exc:
            add("SOL-PRAGMA-INVALID", "minor", f"unparseable pragma: {exc}", start)
            return
        kernel.each(lambda f: add("SOL-" + f["id"], f["severity"], f["summary"], start), review["findings"])

    kernel.each_star(review_pragma, pragmas)
    contracts = parse_source(raw)
    function_at = _function_lookup(contracts)
    origins = list(_ORIGIN.finditer(clean))
    positions = _identifier_positions(clean) if origins else {}
    compared: dict[str, list[int]] = {}  # per name: the offsets of its uses compared with a principal, judged once

    def tx_origin(m: re.Match) -> None:
        authz = _origin_is_authorization(clean, m, positions, compared, function_at)
        add("SOL-TX-ORIGIN", "major" if authz else "minor",
            "tx.origin used in an authorization comparison (phishable through any contract the user calls; use msg.sender)"
            if authz else "tx.origin read: never use it for authorization", m.start())

    kernel.each(tx_origin, origins)
    kernel.each(lambda m: add(
        "SOL-SELFDESTRUCT", "major", "selfdestruct: deprecated, since EIP-6780 (Cancun) it only deletes code in the creating "
        "transaction, and it breaks proxy implementations", m.start()), re.finditer(r"\b(selfdestruct|suicide)\s*\(", clean))
    exposed: set[int] | None = None  # computed on the first delegatecall only: most sources have none and guard analysis is not free

    def delegatecall(pos: int) -> None:
        nonlocal exposed
        if exposed is None:
            exposed = _exposed_ids(contracts)
        fn = function_at(pos)
        public = fn is None or id(fn) in exposed
        add("SOL-DELEGATECALL", "major" if public else "minor",
            "delegatecall in a public/external function with no access control: the callee runs with this contract's storage"
            if public else "delegatecall: callee code runs with this contract's storage and balance; confirm the target is trusted",
            pos)

    sites = _CallSites(clean)
    verdict = sites.verdicts()

    def low_level(m: re.Match) -> None:
        if m.group(1) == "delegatecall":
            delegatecall(m.start())
        if not verdict[m.start()]:
            add("SOL-UNCHECKED-LOW-LEVEL-CALL", "major",
                f".{m.group(1)}(...) result is discarded: a failed call goes unnoticed (check the returned bool)", m.start())

    kernel.each(low_level, _LOW_LEVEL.finditer(clean))
    kernel.each(lambda m: delegatecall(m.start()), _ASM_DELEGATECALL.finditer(clean))
    status = emission_status(contracts)
    out.extend({"id": "SOL-MISSING-EVENT", "severity": "minor",
                "summary": redact(f"{contract['name']}.{fn['signature']} changes state but emits no event (directly or via same-file callees)"),
                "location": f"{rel}:{fn['line']}"}
               for contract in contracts for fn in contract["functions"] if status.get(id(fn)) == "missing")
    return out


def _collect(root: Path, start: Path) -> tuple[list[tuple[str, str]], dict, list[str]]:
    """[(relative path, text)] of the .sol files under start, the skip counters, and one reason (a label and a path) per
    in-scope input that was not analysed: a symlink, a file over the size limit, a binary or unreadable file, the file limit.
    Foundry test and script files are out of scope by design and only counted. Dependency and build directories (SKIP_DIRS, such
    as lib/ and out/) are out of scope by design: they are listed by relative path under `excluded_dirs` and never make the
    status fail. Only in-scope input that was not analysed, or no in-scope input at all, fails closed."""
    skipped = {"symlinks": 0, "test_files": 0, "too_large": 0, "binary": 0, "unreadable": 0, "excluded_dirs": [], "limit_reached": False}
    reasons: list[str] = []
    files: list[tuple[str, str]] = []

    def rel(path: Path) -> str:
        return path.relative_to(root).as_posix()

    if start.is_file():
        candidates = [start]
    else:
        candidates = []

        def unlistable(err: OSError) -> None:  # os.walk would skip the tree silently: the scan must say it did not look there
            where = Path(err.filename) if err.filename else start
            try:
                label = rel(where)
            except ValueError:
                label = where.name
            skipped["unreadable"] += 1
            reasons.append(f"directory cannot be listed, its .sol files not scanned: {label}")

        def keeps(child: Path) -> bool:
            if child.is_symlink():
                skipped["symlinks"] += 1
                reasons.append(f"symlinked directory skipped: {rel(child)}")
            elif child.name in SKIP_DIRS:
                skipped["excluded_dirs"].append(rel(child))
            else:
                return True
            return False

        def walk(dirpath: str, dirnames: list[str], filenames: list[str]) -> None:
            dirnames[:] = [name for name in sorted(dirnames) if keeps(Path(dirpath) / name)]
            candidates.extend(Path(dirpath) / name for name in sorted(filenames) if name.endswith(".sol"))

        kernel.each_star(walk, os.walk(start, followlinks=False, onerror=unlistable))

    def read_source(path: Path) -> bool | None:
        """Add one candidate to `files`, or say why not; True once the file limit stops the scan."""
        if path.is_symlink():
            skipped["symlinks"] += 1
            reasons.append(f"symlink skipped: {rel(path)}")
            return None
        if path.name.endswith((".t.sol", ".s.sol")):
            skipped["test_files"] += 1
            return None
        if len(files) >= MAX_FILES:
            skipped["limit_reached"] = True
            reasons.append(f"file limit of {MAX_FILES} reached, further .sol files not scanned")
            return True
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):  # a FIFO or device blocks the read (or never ends): not a source file
                skipped["unreadable"] += 1
                reasons.append(f"not a regular file, skipped: {rel(path)}")
                return None
            if info.st_size > MAX_FILE_BYTES:
                skipped["too_large"] += 1
                reasons.append(f"over {MAX_FILE_BYTES} bytes, skipped: {rel(path)}")
                return None
            data = path.read_bytes()
        except OSError:
            skipped["unreadable"] += 1
            reasons.append(f"unreadable, skipped: {rel(path)}")
            return None
        if b"\0" in data:
            skipped["binary"] += 1
            reasons.append(f"binary, skipped: {rel(path)}")
            return None
        files.append((rel(path), data.decode("utf-8", errors="replace")))
        return None

    kernel.first(read_source, sorted(candidates, key=rel))
    return files, skipped, reasons


_OPENER = {")": "(", "]": "[", "}": "{"}
# a function at file level with a visibility keyword outside its own parameter list (a function-type parameter such as
# `function() external` has its own), or a modifier, constructor, receive or fallback keyword: no contract body holds it
_TOP_LEVEL_FUNCTION = re.compile(r"\bfunction\b[^;{]*?\b(?:external|public|internal|private)\b")
_TOP_LEVEL_OTHER = re.compile(r"\b(?:modifier|constructor|receive|fallback)\s*\(")


def _outside_parens(text: str) -> str:
    """`text` with every parenthesised span blanked to spaces (length kept): the header words outside any parameter list."""
    runs = re.findall(r"[()]|[^()]+", text)
    depths = accumulate(runs, _paren_depth, initial=0)
    return "".join(" " if run in "()" else " " * len(run) if depth else run for run, depth in zip(runs, depths))


def source_problems(raw: str) -> list[str]:
    """Labels of what makes a Solidity source unparseable, never its text: unbalanced brackets (a truncated file always has them)
    and a declaration outside every contract body. Linear in the source size; [] means the source parses."""
    clean = strip_source(raw)
    problems: list[str] = []
    stack: list[str] = []

    def mismatched(m: re.Match) -> bool | None:
        c = m.group()
        if c in "([{":
            stack.append(c)
        elif not stack or stack.pop() != _OPENER[c]:
            return True
        return None

    if kernel.first(mismatched, re.finditer(r"[()\[\]{}]", clean)) or stack:
        problems.append("unbalanced brackets: the source is truncated or malformed")
    # the text outside every brace pair, where only file-level declarations may appear
    braces = list(re.finditer(r"[{}]", clean))
    depths = accumulate(braces, lambda depth, m: max(depth + (1 if m.group() == "{" else -1), 0), initial=0)
    gaps = zip([0, *(m.end() for m in braces)], [*(m.start() for m in braces), len(clean)], depths)
    joined = " ".join(clean[a:b] for a, b, depth in gaps if depth == 0)
    if _TOP_LEVEL_FUNCTION.search(_outside_parens(joined)) or _TOP_LEVEL_OTHER.search(joined):
        problems.append("a function, modifier, constructor, receive or fallback outside any contract body")
    return problems


def _tool_status(binary: str) -> str:
    return "available:not-invoked" if shutil.which(binary) else "skipped:tool-missing"


def run(args, ctx) -> dict:
    if ctx.dry_run:
        return {"status": "ok", "dry_run": True, "files_scanned": 0,
                "skipped": {"symlinks": 0, "test_files": 0, "too_large": 0, "binary": 0, "unreadable": 0, "excluded_dirs": [], "limit_reached": False},
                "counts": {name: 0 for name in SEVERITIES}, "findings": [], "findings_total": 0,
                "tools": {"slither": "skipped:dry-run", "forge": "skipped:dry-run"},
                "summary": "dry-run: sol_contract_lint would scan *.sol files under --path within --root"}
    root = ctx.root.resolve()
    target = (root / args.path).resolve()
    if not target.is_relative_to(root):
        raise SwarmError(ErrorCode.E_INPUT, f"--path {args.path!r} leaves the repository root")
    if not target.exists():
        raise SwarmError(ErrorCode.E_INPUT, f"--path {args.path!r} does not exist under {root}")
    files, skipped, reasons = _collect(root, target)
    findings: list[dict] = []

    def analyse(rel: str, text: str) -> None:
        try:
            findings.extend(lint_source(rel, text))
        except RecursionError:  # the call walk of the guard analysis is deeper than the interpreter allows: the file is not analysed
            reasons.append(f"{rel}: call depth exceeds the call-depth limit (the interpreter's recursion limit, "
                           f"{sys.getrecursionlimit()}), the call walk stopped")
            return
        # an unparseable file (truncated, or a declaration outside every contract) is not fully analysed: it fails closed
        reasons.extend(f"{rel}: {problem}" for problem in source_problems(text))

    kernel.each_star(analyse, files)
    # fail closed: an in-scope input that was not analysed, or no in-scope input at all, must not read as ok
    findings.extend({"id": item["id"], "severity": item["severity"], "summary": item["summary"], "location": ".:0"}
                    for item in incomplete_findings([redact(reason) for reason in reasons], len(files)))
    findings.sort(key=lambda f: (f["location"].rsplit(":", 1)[0], int(f["location"].rsplit(":", 1)[1]), -SEV_RANK[f["severity"]], f["id"]))
    counts = {name: sum(1 for f in findings if f["severity"] == name) for name in SEVERITIES}
    failing = counts["major"] + counts["blocker"]
    return {"status": scan_status(findings), "files_scanned": len(files), "skipped": skipped, "counts": counts,
            "findings": findings[:MAX_FINDINGS], "findings_total": len(findings),
            "tools": {"slither": _tool_status("slither"), "forge": _tool_status("forge")},
            "summary": f"{len(files)} file(s) scanned, {len(findings)} finding(s), {failing} major or worse"}


def add_args(p) -> None:
    p.add_argument("--path", default=".", help="file or directory under --root to scan")


if __name__ == "__main__":
    sys.exit(AgentScript("A26", "sol_contract_lint", run, description=__doc__ or "", add_args=add_args).main())
