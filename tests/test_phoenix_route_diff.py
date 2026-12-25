"""U39: enumerated Phoenix-vs-Rust route diff.

Enumerates both route inventories from source (no running servers):
- Phoenix: ``router.ex`` verbs inside ``scope`` blocks + ``endpoint.ex`` socket
  (and the channel topics that socket serves).
- Rust: axum ``.route(...)`` registrations in the production parts of every
  ``crates/gsd-server/src/*.rs`` file, with ``#[cfg(test)]`` items and
  ``mod tests`` blocks excised (the admission-test ``/slow``/``/hang``
  routes are test-only and excluded); production code after a closed test
  module is inventoried again.

Canonical form: path params collapse positionally (``:thread`` and ``:id`` are
the same segment), one leading ``/api`` (Phoenix) or ``/v1`` (Rust) prefix is
stripped. Every remaining delta must be named in the allowlists below with a
reason; an allowlist entry that no longer matches a real delta fails as stale,
and a delta missing from the allowlist fails as unexplained.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROUTER = ROOT / "elixir/swarm_control/lib/swarm_control/router.ex"
ENDPOINT = ROOT / "elixir/swarm_control/lib/swarm_control/endpoint.ex"
RUST_LIB = ROOT / "crates/gsd-server/src/lib.rs"

_VERBS = r"(get|post|delete|put|patch|head|options|trace)"


def _canon(path: str, prefix: str) -> str:
    # Strip only the owning surface's prefix (Phoenix "/api", Rust "/v1"):
    # stripping either on both would collapse a foreign-prefix route such
    # as Phoenix "/v1/health" or Rust "/api/health" onto (GET, "/health").
    path = re.sub(r":[A-Za-z_]\w*", ":p", path)
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        return path[len(prefix) :] or "/"
    return path


def _add_route(routes: set[tuple[str, str]], route: tuple[str, str]) -> None:
    # A duplicate canonical route is inventoried once, not rejected:
    # legitimate registrations can share method+path while differing by
    # host/constraint (Phoenix) or by handler verb already expanded by
    # the caller (Rust), and the canonical inventory is a set of
    # method+path pairs, so such a pair is one inventory entry.
    routes.add(route)


_MODULE = r"[A-Z][\w]*(?:\s*\.\s*[A-Z][\w]*)*"


def _norm_module(name: str) -> str:
    return re.sub(r"\s*\.\s*", ".", name.strip())


def _elixir_aliases(code: str) -> dict[str, str]:
    # Ordered single pass (F-21): a later alias may not silently overwrite
    # an earlier one -- the same key bound to two different targets in one
    # file (module-level vs function-local shadowing) is ambiguous and
    # fails closed instead of resolving a plug to whichever came last.
    aliases: dict[str, str] = {}

    def _put(key: str, target: str) -> None:
        if key in aliases and aliases[key] != target:
            raise AssertionError(f"ambiguous Elixir alias {key!r} bound to both {aliases[key]!r} and {target!r} in one file; shadowing aliases make plug resolution scope-dependent and cannot be inventoried")
        aliases[key] = target

    for m in re.finditer(rf"\balias\s+(?:({_MODULE})\s*\.\s*\{{([^}}]*)\}}|({_MODULE})(?:\s*,\s*as:\s*({_MODULE}))?)", code):
        if m.group(2) is not None:
            base = _norm_module(m.group(1))
            for item in m.group(2).split(","):
                item = _norm_module(item)
                if re.fullmatch(_MODULE, item):
                    _put(item.split(".")[-1], f"{base}.{item}")
        elif m.group(4):
            _put(_norm_module(m.group(4)), _norm_module(m.group(3)))
        else:
            target = _norm_module(m.group(3))
            _put(target.split(".")[-1], target)
    return aliases


def _elixir_aliases_upto(code: str, pos: int) -> dict[str, str]:
    # Aliases in effect before `pos` (F-21): a plug resolves against the
    # aliases preceding it, never ones declared after it.
    return _elixir_aliases(code[:pos])


def _resolve_module(name: str, aliases: dict[str, str]) -> str:
    name = _norm_module(name)
    for _ in range(10):
        parts = name.split(".")
        hit = next(((".".join(parts[:i]), i) for i in range(len(parts), 0, -1) if ".".join(parts[:i]) in aliases), None)
        if hit is None or aliases[hit[0]] == hit[0]:
            return name
        key, i = hit
        name = aliases[key] + ("." + ".".join(parts[i:]) if i < len(parts) else "")
    return name


# Phoenix route macros that carry a quoted path (`live` is a GET).
_ROUTE_MACROS = r"(get|post|delete|put|patch|head|options|trace|connect|live)"
# Channel topics pinned inside SwarmControl.Socket (F-19): the socket
# handler module serves exactly these topics on the (WS, /socket) route;
# adding a `channel` line there changes the served surface and must fail.
_SOCKET_CHANNEL_TOPICS: frozenset[str] = frozenset({"loop:transitions"})
# Macros that expand to many routes without a single quoted verb+path line;
# seeing one must fail loudly instead of silently under-counting.
_UNPARSED_ROUTE_MACROS = ("resources", "forward", "match")


_SIGIL_PAIRED = {"(": ")", "[": "]", "{": "}", "<": ">"}
# Legal Elixir sigil delimiters only (paired brackets plus / | " ' _ #): any
# other `~<letter><punct>` in code (e.g. `~x,...`, `a ~b c`) is not a sigil
# and must not mask following do/end/verb tokens.
_SIGIL_DELIMS = set(_SIGIL_PAIRED) | set("/|\"'_#")


def _code_only(line: str, state: dict | None = None) -> str:
    # Blank string/charlist/sigil contents and drop any trailing comment so
    # `do`/`end` block counting never sees keywords (or a `#`) inside a
    # literal or prose. Covers double-quoted strings, single-quoted
    # charlists, triple-quoted heredocs, and sigils (~s/.../, ~c"...",
    # ~s(...)); `state` carries an unterminated literal across lines when
    # the caller passes the same dict in.
    # (`pipe_through` lines carry no path and register no route on their own.)
    if state is None:
        state = {}
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        mode = state.get("mode")
        if mode == "string":
            if line.startswith(state["close"], i):
                i += len(state["close"])
                state.clear()
            elif line[i] == "\\":
                i += 2
            else:
                i += 1
            continue
        if mode == "sigil":
            if line[i] == "\\":
                i += 2
            elif state.get("stack"):
                if line[i] in _SIGIL_PAIRED:
                    state["stack"].append(_SIGIL_PAIRED[line[i]])
                elif line[i] == state["stack"][-1]:
                    state["stack"].pop()
                    if not state["stack"]:
                        state.clear()
                        i += 1
                        while i < n and line[i].isascii() and line[i].isalpha():
                            i += 1
                        continue
                i += 1
            elif line[i] == state["close"]:
                i += 1
                state.clear()
                while i < n and line[i].isascii() and line[i].isalpha():
                    i += 1
            else:
                i += 1
            continue
        ch = line[i]
        if ch == "#":
            break
        if ch == "?" and i + 1 < n and not (
            i > 0 and (line[i - 1].isalnum() or line[i - 1] in "_@")
        ):
            # Char literal (?#, ?", ?a, ?\n): its character opens nothing.
            i += 1
            if i < n and line[i] == "\\":
                i += 1
                if i < n and line[i] == "u" and i + 1 < n and line[i + 1] == "{":
                    while i < n and line[i] != "}":
                        i += 1
                if i < n:
                    i += 1
            elif i < n:
                i += 1
            out.append(" ")
            continue
        if line.startswith('"""', i) or line.startswith("'''", i):
            state.update(mode="string", close=line[i : i + 3], heredoc=True)
            out.append('""')
            i += 3
            continue
        if ch in "\"'":
            state.update(mode="string", close=ch, heredoc=False)
            out.append('""')
            i += 1
            continue
        if (
            ch == "~"
            and i + 2 < n
            and line[i + 1] in "cCrRsSwW"
            and line[i + 2] in _SIGIL_DELIMS
            and not (i > 0 and (line[i - 1].isalnum() or line[i - 1] in "_@"))
        ):
            delim = line[i + 2]
            if delim in _SIGIL_PAIRED:
                state.update(mode="sigil", stack=[_SIGIL_PAIRED[delim]])
            else:
                state.update(mode="sigil", stack=[], close=delim)
            out.append('""')
            i += 3
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_quoted(raw: str, start: int = 0) -> str:
    m = re.search(r'"((?:\\.|[^"\\])*)"', raw[start:])
    if not m:
        raise AssertionError(f"unparsed quoted path (expected a plain string literal): {raw.strip()}")
    path = m.group(1)
    if "#{" in path or "\\" in path:
        raise AssertionError(f"unparsed Phoenix route path with interpolation/escapes cannot be inventoried literally: {raw.strip()}")
    return path


def _socket_topics() -> set[str]:
    # F-19: inventory the `channel` topics inside the socket handler and
    # pin them exactly; a new topic hides behind the pinned (WS, /socket).
    candidates: list[Path] = []
    seen: set[Path] = set()
    for base in (ROOT / "elixir/swarm_control/lib", ENDPOINT.parent):
        if base.exists():
            for p in sorted(base.rglob("*.ex")):
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    candidates.append(p)
    hits: list[tuple[Path, str]] = []
    for p in candidates:
        st: dict = {}
        code = "\n".join(_code_only(r, st) for r in p.read_text().splitlines())
        if st:
            raise AssertionError(f"unterminated Elixir literal in {p} cannot be inventoried")
        if re.search(r"\bdefmodule\s+SwarmControl\.Channels\.UserSocket\b", code):
            hits.append((p, code))
    if len(hits) != 1:
        raise AssertionError(f"socket handler SwarmControl.Channels.UserSocket must be defined in exactly one lib file to inventory its channel topics (found {len(hits)}: {[str(p) for p, _ in hits]!r})")
    path, code = hits[0]
    if re.search(r"\b(?:import|require)\s+", code) or re.search(r"\bdefmacro(?:p)?\b", code):
        raise AssertionError(f"unparsed import/require/defmacro in socket handler {path} hides channel topics from this inventory; use textual channel macros in SwarmControl.Channels.UserSocket")
    for use_m in re.finditer(rf"\buse\s*\(?\s*({_MODULE})", code):
        if _resolve_module(use_m.group(1), _elixir_aliases(code)) != "Phoenix.Socket":
            raise AssertionError(f"unparsed `use {use_m.group(1)}` in socket handler {path} hides channel topics from this inventory; use only Phoenix.Socket in SwarmControl.Channels.UserSocket")
    topics: set[str] = set()
    raw_lines = path.read_text().splitlines()
    for raw_line, line in zip(raw_lines, code.splitlines()):
        cm = re.search(r"\bchannel\b", line)
        if not cm:
            continue
        ch = re.match(r'\s*channel\s*(?:\(\s*)?""', line)
        if not ch:
            raise AssertionError(f"unparsed socket channel in {path} (variable/interpolated/multi-line channel topic cannot be inventoried): {line.strip()!r}")
        hm = re.match(rf'\s*,?\s*({_MODULE})\b', line[ch.end() :])
        if not hm:
            raise AssertionError(f"unparsed socket channel handler in {path} (expected a plain handler module): {line.strip()!r}")
        topics.add(_extract_quoted(raw_line, cm.start()))
    if topics != set(_SOCKET_CHANNEL_TOPICS):
        raise AssertionError(f"socket channel topics {sorted(topics)!r} in {path} differ from the pinned {_SOCKET_CHANNEL_TOPICS!r} behind the (WS, /socket) route; update the pin deliberately")
    return topics


def phoenix_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    scopes: list[tuple[str, int]] = []  # (prefix, block depth before its `do`)
    depth = 0
    pending: str | None = None  # a verb whose quoted path is on a later line
    pending_scope: tuple[str, int] | None = None  # scope prefix awaiting its `do` (multi-line scope)
    literal_state: dict = {}  # Elixir literal spanning lines (e.g. heredoc)
    router_code_lines: list[str] = []
    for raw in ROUTER.read_text().splitlines():
        # All detection runs on the masked line: a verb/scope/do/end inside
        # a string, heredoc, sigil, charlist, char literal or comment must
        # never register. The quoted path itself is read back from `raw`
        # only at the offset the masked verb/scope was found at.
        _carried = dict(literal_state) if literal_state else None
        code = _code_only(raw, literal_state)
        router_code_lines.append(code)
        if _carried and not _carried.get("heredoc"):
            raise AssertionError(f"unterminated Elixir literal spans lines in router.ex and would swallow route/scope lines (use a heredoc or close it on its line): {raw.strip()}")
        # Fail loudly on a route/scope macro preceded by anything but
        # whitespace on its line (`;`, a `do`/`end`, `(scope ...`/`(get ...`,
        # ...): the anchored registrations below would silently
        # under-count it (e.g. `(scope "/evil" do` never recording the
        # prefix, so the following verb inventories unprefixed).
        for _m in re.finditer(rf"\b(scope|{_ROUTE_MACROS}|{'|'.join(_UNPARSED_ROUTE_MACROS)})\b", code):
            if code[: _m.start()].strip():
                raise AssertionError(f"unparsed mid-line Phoenix route/scope macro (put it on its own line so it can be inventoried): {raw.strip()}")
        tokens = [
            t.group(1)
            for t in re.finditer(r"\b(do|end|fn)\b", code)
            if not (t.group(1) == "do" and code[t.end() : t.end() + 1] == ":")
        ]
        # A verb (or a pending verb's path line) sharing its line with a
        # do/end/fn token would be registered after that token pops its
        # scope (`get "/health", ... end` inside scope "/evil" lost the
        # prefix): fail loudly instead of inventorying it unprefixed.
        _verb_at_start = re.match(rf"\s*({_ROUTE_MACROS})\b", code)
        if tokens and (_verb_at_start or (pending is not None and code.strip().startswith('""'))):
            raise AssertionError(f"unparsed Phoenix route sharing a line with do/end/fn (put the route on its own line so its scope prefix applies): {raw.strip()}")
        scope_prefix: str | None = None
        scope_base = depth
        if re.match(r'\s*scope\s+""', code):
            if re.search(r"\bdo\s*:", code):
                raise AssertionError(f"unparsed Phoenix scope with keyword `do:` cannot be inventoried: {raw.strip()}")
            scope_prefix = _extract_quoted(raw)
            scope_base = depth
        elif re.match(r"\s*scope\b", code):
            raise AssertionError(f"unparsed Phoenix scope without a quoted prefix: {raw.strip()}")
        for tok in tokens:
            if tok == "do":
                if scope_prefix is not None:
                    scopes.append((scope_prefix, depth))
                    scope_prefix = None
                elif pending_scope is not None:
                    scopes.append(pending_scope)
                    pending_scope = None
                depth += 1
            elif tok == "fn":
                depth += 1
            else:
                depth -= 1
                while scopes and depth <= scopes[-1][1]:
                    scopes.pop()
                if depth < 0:
                    raise AssertionError(f"unbalanced `end` in router.ex at: {raw.strip()}")
        if scope_prefix is not None:
            if pending_scope is not None:
                raise AssertionError(f"unparsed multi-line Phoenix scope (previous scope never got its `do`): {raw.strip()}")
            pending_scope = (scope_prefix, scope_base)
        if pending is not None:
            if code.strip().startswith('""'):
                prefix = "".join(p.rstrip("/") for p, _ in scopes)
                _add_route(routes, (pending, _canon(prefix + _extract_quoted(raw), "/api")))
                pending = None
            elif code.strip() == "":
                pass
            else:
                raise AssertionError(f"unparsed Phoenix route macro (expected a quoted path on the next line): {raw.strip()}")
        elif (verb := re.match(rf"\s*({_ROUTE_MACROS})\b", code)):
            rest = code[verb.end() :].lstrip()
            if rest.startswith("("):
                rest = rest[1:].lstrip()
            method = "GET" if verb.group(1) == "live" else verb.group(1).upper()
            if rest.startswith('""'):
                prefix = "".join(p.rstrip("/") for p, _ in scopes)
                _add_route(routes, (method, _canon(prefix + _extract_quoted(raw, verb.end()), "/api")))
            elif rest == "":
                pending = method
            else:
                raise AssertionError(f"unparsed Phoenix route macro (expected a quoted path): {raw.strip()}")
        elif (unparsed := re.match(rf"\s*({'|'.join(_UNPARSED_ROUTE_MACROS)})\b", code)):
            raise AssertionError(f"unparsed Phoenix route macro {unparsed.group(1)!r} expands to many routes: {raw.strip()}")
    if literal_state:
        raise AssertionError(f"unterminated Elixir literal in router.ex at end of file: {literal_state.get('close')!r}")
    if pending is not None:
        raise AssertionError(f"Phoenix route verb without a quoted path: {pending}")
    if pending_scope is not None:
        raise AssertionError(f"unparsed Phoenix scope without a `do` block: {pending_scope[0]!r}")
    if scopes or depth != 0:
        raise AssertionError(f"unbalanced scope/do/end blocks in router.ex (depth={depth}, open scopes={scopes})")
    # F-66: contributor-defined route macros/imports are uninventoriable.
    # Any `import`/`require` in router.ex can bring in a macro helper, any
    # defmacro/defmacrop defined in lib and invoked in router.ex expands to
    # routes this textual inventory cannot see, and any unknown bare or
    # qualified call with a quoted first argument (`admin_route "/admin"`,
    # `Helper.admin_route "/admin"`) is a route this inventory cannot see.
    _router_code_all = "\n".join(router_code_lines)
    if re.search(r"\b(?:import|require)\s+", _router_code_all):
        raise AssertionError("unparsed import/require of a macro helper in router.ex hides routes from this inventory; register routes with textual Phoenix verb macros in router.ex")
    # F-1: compile-time hooks expand to uninventoried routes without any
    # macro name appearing in router.ex: `use Helper` invokes Helper's
    # __using__/1 (which may quote Phoenix.Router.get("/admin", ...)) and
    # `@before_compile Helper` invokes its __before_compile__/1. The
    # defmacro-name scan below only fires when the macro name such as
    # __using__ appears verbatim in router.ex, so reject every non-
    # Phoenix.Router `use` and every compile-hook attribute outright.
    _router_aliases_early = _elixir_aliases(_router_code_all)
    for _ruse_m in re.finditer(rf"\buse\s*\(?\s*({_MODULE})", _router_code_all):
        _resolved_ruse = _resolve_module(_ruse_m.group(1), _router_aliases_early)
        if _resolved_ruse != "Phoenix.Router":
            raise AssertionError(f"unparsed contributor-defined macro via `use {_ruse_m.group(1)}` in router.ex hides routes from this inventory (resolves to {_resolved_ruse!r}); use only Phoenix.Router in router.ex")
    if re.search(r"@\s*(?:before_compile|after_compile|on_definition)\b", _router_code_all):
        raise AssertionError("unparsed compile-time hook (@before_compile/@after_compile/@on_definition) in router.ex hides routes from this inventory; register routes with textual Phoenix verb macros in router.ex")
    # F-76: endpoint.ex macro invocations are scanned too: a defmacro
    # helper invoked there can expand to an uninventoried plug/socket
    # with no plug/socket token in the endpoint text.
    _endpoint_state_macro: dict = {}
    _endpoint_code_all = "\n".join(_code_only(_r, _endpoint_state_macro) for _r in ENDPOINT.read_text().splitlines())
    if re.search(r"\b(?:import|require)\s+", _endpoint_code_all):
        raise AssertionError("unparsed import/require of a macro helper in endpoint.ex hides plugs/sockets from this inventory; use textual plug/socket macros in endpoint.ex")
    for _use_m in re.finditer(rf"\buse\s*\(?\s*({_MODULE})", _endpoint_code_all):
        _resolved_use = _resolve_module(_use_m.group(1), _elixir_aliases(_endpoint_code_all))
        if _resolved_use != "Phoenix.Endpoint":
            raise AssertionError(f"unparsed contributor-defined macro via `use {_use_m.group(1)}` in endpoint.ex hides plugs/sockets/routes from this inventory (resolves to {_resolved_use!r}); use only Phoenix.Endpoint in endpoint.ex")
    _macro_sources = sorted((ROOT / "elixir/swarm_control/lib").rglob("*.ex"))
    for _primary_file in (ROUTER, ENDPOINT):
        if _primary_file not in _macro_sources and _primary_file.exists():
            _macro_sources.append(_primary_file)
    for _extra in _macro_sources:
        _st: dict = {}
        _ecode = "\n".join(_code_only(_r, _st) for _r in _extra.read_text().splitlines())
        for _mm in re.finditer(r"\bdefmacro(?:p)?\s*\(?\s*([a-z_]\w*)", _ecode):
            if re.search(rf"\b{re.escape(_mm.group(1))}\b", _router_code_all):
                raise AssertionError(f"unparsed contributor-defined route macro {_mm.group(1)!r} defined in {_extra} and invoked in router.ex hides routes from this inventory; use textual Phoenix verb macros")
            if re.search(rf"\b{re.escape(_mm.group(1))}\b", _endpoint_code_all):
                raise AssertionError(f"unparsed contributor-defined macro {_mm.group(1)!r} defined in {_extra} and invoked in endpoint.ex hides plugs/sockets/routes from this inventory; use textual plug/socket macros in endpoint.ex")
    _allowed_bare = {"pipeline", "plug", "scope", "pipe_through", "get", "post", "delete", "put", "patch", "head", "options", "trace", "connect", "live", "use"}
    for _code_line in router_code_lines:
        _bare = re.match(r'\s*([a-z_]\w*)\s*\(?\s*""', _code_line)
        if _bare and _bare.group(1) not in _allowed_bare:
            raise AssertionError(f"unparsed contributor-defined route macro {_bare.group(1)!r} in router.ex hides routes from this inventory; use textual Phoenix verb macros: {_code_line.strip()!r}")
        if re.match(r'\s*(?:[A-Z][\w.]*|[a-z_]\w*)\.\s*[a-z_]\w*\s+(?:\(?\s*"")', _code_line) or re.match(r'\s*(?:[A-Z][\w.]*|[a-z_]\w*)\s*\.\s*[a-z_]\w*\s*\(?\s*""', _code_line):
            raise AssertionError(f"unparsed qualified route macro call in router.ex hides routes from this inventory; use textual Phoenix verb macros: {_code_line.strip()!r}")
    # F-73: inventory/allowlists plugs in router.ex pipelines. A plain
    # plug module (no banned `use`), a local function plug (`plug :fun`
    # / `plug &fun/2` defined in router.ex itself), a capture/dotted
    # plug, or a quoted/dynamic plug can intercept matched routes.
    _router_aliases = _elixir_aliases(_router_code_all)
    for _plug_m in re.finditer(r"\bplug\b", _router_code_all):
        _rest = _router_code_all[_plug_m.end() :]
        if re.match(r"\s*\(?\s*(?:\{\s*)?\s*&", _rest) or re.match(rf"\s*\(?\s*(?:\{{\s*)?\s*(?:{_MODULE}|[a-z_]\w*)\s*\.\s*[a-z_]\w*\s*/\s*\d+", _rest):
            raise AssertionError(f"unparsed plug form in router.ex serves routes outside this inventory (variable/dynamic/capture/local-function plugs cannot be inventoried): {_rest.strip()[:60]!r}")
        _cap_r = re.match(rf"\s*\(?\s*(?:\{{\s*)?\s*({_MODULE}|:\w+)\b", _rest)
        if not _cap_r:
            raise AssertionError(f"unparsed plug form in router.ex serves routes outside this inventory (variable/dynamic/capture/local-function plugs cannot be inventoried): {_rest.strip()[:60]!r}")
        _captured_r = _cap_r.group(1)
        if re.match(r"\.\s*[a-z_]\w*", _rest[_cap_r.end() :].lstrip()):
            raise AssertionError(f"unparsed plug form in router.ex serves routes outside this inventory (dotted-function plug cannot be inventoried): {_rest.strip()[:60]!r}")
        _resolved_r = _captured_r if _captured_r.startswith(":") else _resolve_module(_captured_r, _elixir_aliases_upto(_router_code_all, _plug_m.start()))
        if _resolved_r not in ("Plug.Parsers", "SwarmControl.Auth", "SwarmControl.NativeGuard", "SwarmControl.ControlMutation"):
            raise AssertionError(f"unparsed plug {_resolved_r!r} in router.ex serves routes outside this inventory/pipeline allowlist: {_plug_m.group(0).strip()!r} {_captured_r!r}")
    # Any other Phoenix.Router/Endpoint module would serve uninventoried
    # routes: fail loudly rather than only counting router.ex/endpoint.ex.
    _primary = {
        (ROOT / "elixir/swarm_control/lib/swarm_control/router.ex").resolve(): "Phoenix.Router",
        (ROOT / "elixir/swarm_control/lib/swarm_control/endpoint.ex").resolve(): "Phoenix.Endpoint",
        (ROOT / "elixir/swarm_control/lib/swarm_control/channels/user_socket.ex").resolve(): "Phoenix.Socket",
    }
    for extra in sorted((ROOT / "elixir/swarm_control/lib").rglob("*.ex")):
        extra_state: dict = {}
        extra_code = "\n".join(_code_only(raw, extra_state) for raw in extra.read_text().splitlines())
        if extra_state:
            raise AssertionError(f"unterminated Elixir literal in {extra} cannot be inventoried")
        extra_aliases = _elixir_aliases(extra_code)
        _seen_primary = False
        for use_m in re.finditer(rf"\buse\s*\(?\s*({_MODULE})", extra_code):
            resolved = _resolve_module(use_m.group(1), extra_aliases)
            if resolved in ("Phoenix.Router", "Phoenix.Endpoint", "Plug.Router", "Phoenix.Socket", "Phoenix.Channel"):
                if _primary.get(extra.resolve()) == resolved and not _seen_primary:
                    _seen_primary = True
                    continue
                if resolved == "Phoenix.Socket" and extra.name in ("socket.ex", "user_socket.ex") and not _seen_primary:
                    _seen_primary = True
                    continue
                # Channel modules live under channels/ and are served via
                # the socket's channel/2 declarations (inventoried with
                # the socket), not as standalone route servers.
                if resolved == "Phoenix.Channel" and "channels" in extra.parts:
                    continue
                raise AssertionError(f"unparsed Phoenix router/endpoint module {extra} serves routes outside router.ex/endpoint.ex: {use_m.group(0).strip()!r} (resolves to {resolved!r})")
    endpoint_state: dict = {}
    endpoint_lines = ENDPOINT.read_text().splitlines()
    endpoint_code = "\n".join(_code_only(raw, endpoint_state) for raw in endpoint_lines)
    if endpoint_state:
        raise AssertionError("unterminated Elixir literal in endpoint.ex cannot be inventoried")
    endpoint_aliases = _elixir_aliases(endpoint_code)
    # F-58: endpoint.ex/router.ex are known files, not exempt files. A
    # second module defined in endpoint.ex (e.g. a Plug.Router) must be
    # inventoried/rejected here too; a second `defmodule` in either
    # primary file is therefore rejected outright, regardless of use.
    for _f, _code, _label in ((ENDPOINT, endpoint_code, "endpoint.ex"), (ROUTER, "\n".join(router_code_lines), "router.ex")):
        if len(re.findall(r"\bdefmodule\b", _code)) != 1:
            raise AssertionError(f"unparsed extra module definition in {_label} serves routes outside router.ex/endpoint.ex inventory: {[line.strip() for line in _code.splitlines() if 'defmodule' in line]!r}")
    for raw, code in zip(endpoint_lines, endpoint_code.splitlines()):
        # F-69: any socket whose quoted path is not a plain literal on the
        # socket line (interpolated/variable/multi-line) is uninventoriable.
        if len(re.findall(r"\bsocket\b", code)) > 1:
            raise AssertionError(f"unparsed multiple sockets on one line in endpoint.ex (only the first socket path would be inventoried; put each socket on its own line): {raw.strip()!r}")
        if re.search(r"\bsocket\b", code):
            _sock = re.search(r'\bsocket\s+""', code)
            if not _sock:
                raise AssertionError(f"unparsed socket in endpoint.ex (variable/interpolated/multi-line socket path cannot be inventoried; use a single-line socket with a plain quoted path): {raw.strip()!r}")
            # Pin the handler module text as the path is pinned: a
            # different handler serves different channel topics on the
            # same (WS, /socket) route. The path is read at the socket
            # offset, not from the first quoted string on the line, so
            # an earlier quoted string cannot be inventoried as the path.
            _handler_m = re.match(rf'\s*({_MODULE})\b', code[_sock.end() :].lstrip().lstrip(",").lstrip())
            if not _handler_m:
                raise AssertionError(f"unparsed socket handler in endpoint.ex (expected a plain handler module after the socket path): {raw.strip()!r}")
            _handler = _resolve_module(_handler_m.group(1), endpoint_aliases)
            if _handler != "SwarmControl.Channels.UserSocket":
                raise AssertionError(f"unparsed socket handler {_handler!r} in endpoint.ex serves different channel topics on the (WS, /socket) route; pin the expected SwarmControl.Channels.UserSocket handler: {raw.strip()!r}")
            _socket_topics()  # F-19: pin the handler's channel topics too
            _add_route(routes, ("WS", _canon(_extract_quoted(raw, _sock.start()), "/api")))
    for plug_m in re.finditer(r"\bplug\b", endpoint_code):
        rest = endpoint_code[plug_m.end() :]
        # F-58: every capture/dotted-call plug is uninventoriable, even
        # `&Plug.RequestId.call/2` or `&SwarmControl.Router.call/2`
        # (any function/arity may wrap another plug) and variable
        # captures `&req.call/2`. Only a plain module/atom plug (or a
        # plain-module tuple plug) can be inventoried.
        if re.match(r"\s*\(?\s*(?:\{\s*)?\s*&", rest) or re.match(rf"\s*\(?\s*(?:\{{\s*)?\s*(?:{_MODULE}|[a-z_]\w*)\s*\.\s*[a-z_]\w*\s*/\s*\d+", rest):
            raise AssertionError(f"unparsed plug form in endpoint.ex serves routes outside router.ex (variable/dynamic/capture plugs cannot be inventoried): {rest.strip()[:60]!r}")
        _cap = re.match(rf"\s*\(?\s*(?:\{{\s*)?\s*({_MODULE}|:\w+)\b", rest)
        if not _cap:
            raise AssertionError(f"unparsed plug form in endpoint.ex serves routes outside router.ex (variable/dynamic/capture plugs cannot be inventoried): {rest.strip()[:60]!r}")
        captured = _cap.group(1)
        resolved_plug = captured if captured.startswith(":") else _resolve_module(captured, _elixir_aliases_upto(endpoint_code, plug_m.start()))
        if resolved_plug not in ("Plug.RequestId", "SwarmControl.Router"):
            raise AssertionError(f"unparsed plug {resolved_plug!r} in endpoint.ex serves routes outside router.ex: {plug_m.group(0).strip()!r} {captured!r}")
    return routes


_RUST_CHAR = re.compile(r"'(?:\\(?:[nrt\\'\"0]|x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f_]+\})|[^'\\\r\n])'")
_RUST_RAW_STRING = re.compile(r'(?:br|cr|r)(#+)"|(?:br|cr|r)"')


def _rust_token_end(text: str, i: int) -> int | None:
    # End (exclusive) of the Rust string/raw-string/char-literal/comment
    # token starting at i, else None. Lifetimes ('a, 'static) are not
    # char literals and return None.
    n = len(text)
    prev = text[i - 1] if i > 0 else ""
    ident_prev = prev.isalnum() or prev == "_"
    if text.startswith("//", i):
        end = text.find("\n", i)
        return n if end < 0 else end
    if text.startswith("/*", i):
        depth, j = 1, i + 2  # Rust block comments nest.
        while j < n and depth:
            if text.startswith("/*", j):
                depth += 1
                j += 2
            elif text.startswith("*/", j):
                depth -= 1
                j += 2
            else:
                j += 1
        return j
    raw = None if ident_prev else _RUST_RAW_STRING.match(text, i)
    if raw:
        hashes = raw.group(1) or ""
        opener_end = raw.end()
        end = text.find('"' + hashes, opener_end)
        return n if end < 0 else end + 1 + len(hashes)
    if text[i] == '"' or (text[i] == "b" and i + 1 < n and text[i + 1] == '"' and not ident_prev):
        j = i + 1 if text[i] == "b" else i
        j += 1
        while j < n and text[j] != '"':
            j += 2 if text[j] == "\\" else 1
        return min(j + 1, n)
    char_at = i + 1 if text[i] == "b" and i + 1 < n and text[i + 1] == "'" and not ident_prev else i
    if text[char_at] == "'":
        m = _RUST_CHAR.match(text, char_at)
        if m:
            return m.end()
    return None


def _rust_masked(text: str) -> str:
    # Same-length copy with literal/comment contents blanked (newlines
    # kept): searching it cannot match inside a string, raw string, char
    # literal, or comment, and indices still map onto the original.
    out = list(text)
    i = 0
    while i < len(text):
        end = _rust_token_end(text, i)
        if end is None:
            i += 1
            continue
        for j in range(i, end):
            if out[j] != "\n":
                out[j] = " "
        i = end
    return "".join(out)


def _balanced_args(text: str, open_paren: int) -> str:
    # The argument text of the call whose `(` is at open_paren, skipping
    # parentheses inside strings, raw strings, char literals, and comments.
    depth, i = 0, open_paren
    while i < len(text):
        end = _rust_token_end(text, i)
        if end is not None:
            i = end
            continue
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren + 1 : i]
        i += 1
    raise AssertionError("unbalanced parentheses in a Rust .route(...) call")


def _cfg_parse(tokens: list[str], i: int) -> tuple[bool | None, int]:
    # Three-valued cfg evaluation with test=False (production): other
    # atoms (unix, feature=..., ...) are unknown (None).
    if i >= len(tokens):
        return None, i
    tok = tokens[i]
    if tok in ("all", "any", "not") and i + 1 < len(tokens) and tokens[i + 1] == "(":
        vals: list[bool | None] = []
        j = i + 2
        while j < len(tokens) and tokens[j] != ")":
            if tokens[j] == ",":
                j += 1
                continue
            val, j = _cfg_parse(tokens, j)
            vals.append(val)
        if j >= len(tokens):
            raise ValueError("unbalanced cfg expression")
        j += 1  # consume the `)` the loop stopped at
        if tok == "not":
            if len(vals) != 1:
                raise ValueError("cfg not() takes one argument")
            return (None if vals[0] is None else not vals[0]), j
        if tok == "all":
            return (False if any(v is False for v in vals) else True if all(v is True for v in vals) else None), j
        return (True if any(v is True for v in vals) else False if all(v is False for v in vals) else None), j
    if tok == "(":
        val, j = _cfg_parse(tokens, i + 1)
        return val, min(j + 1, len(tokens)) if j < len(tokens) and tokens[j] == ")" else j
    if tok in (")", ",", "="):
        raise ValueError(f"malformed cfg token {tok!r}")
    if tok.startswith('"'):
        # A quoted value is one opaque token, never the bare `test` atom:
        # `feature="test"` (or `"x test"`) must not leak a bare `test`.
        return None, i + 1
    j = i + 1
    if j < len(tokens) and tokens[j] == "=":
        j += 1
        if j >= len(tokens) or tokens[j] in ("(", ")", ",", "="):
            raise ValueError("cfg key without a value")
        j += 1  # exactly one value token: an identifier or one string literal
    return (False if tok == "test" else None), j


def _cfg_tokens(expr: str) -> list[str] | None:
    # Tokenize a cfg expression from the *original* text: string literals
    # stay single quoted tokens (never bare identifiers), comments are
    # skipped, and any other character makes the expression unparseable.
    tokens: list[str] = []
    i = 0
    while i < len(expr):
        if expr[i].isspace():
            i += 1
            continue
        end = _rust_token_end(expr, i)
        if end is not None:
            if expr[i] == '"':
                tokens.append(expr[i:end])
            elif not expr.startswith(("//", "/*"), i):
                return None  # char/raw literal in a cfg: unparseable
            i = end
            continue
        if expr[i] in "(),=":
            tokens.append(expr[i])
            i += 1
            continue
        m = re.match(r"[A-Za-z_]\w*", expr[i:])
        if not m:
            return None
        tokens.append(m.group(0))
        i += m.end()
    return tokens


def _cfg_provably_false(expr: str) -> bool:
    # True only when the cfg expression is false under test=False
    # regardless of unknown atoms: `any(not(test), test)` (always true)
    # and `any(test, unix)` (production on unix) stay, `all(test, unix)`
    # excises. Unknown atoms (unix, feature="x", ...) stay None, so
    # `any(test, feature="x")` stays (fail closed: inventoried).
    # Unparseable expressions stay (fail closed: inventoried).
    tokens = _cfg_tokens(expr)
    if tokens is None:
        return False
    try:
        val, consumed = _cfg_parse(tokens, 0)
    except (IndexError, RecursionError, ValueError):
        return False
    if consumed != len(tokens):
        return False
    return val is False


def _rust_production(text: str, text_masked: str) -> tuple[str, str]:
    # Blank each #[cfg(test)] item and bare `mod tests {}` block (brace-
    # matched on masked text, so braces in literals/comments cannot skew
    # it), keeping same-length production text/mask around them: code
    # after a closed early test module is production again, unlike a
    # truncate-at-first boundary. A cfg(test) fn/impl/struct excises
    # only that item; a `;`-terminated item excises through its `;`.
    starts = []
    for m in re.finditer(r"#\[\s*cfg\s*\(", text_masked):
        depth, expr_end = 0, None
        for j in range(m.end() - 1, len(text_masked)):
            if text_masked[j] == "(":
                depth += 1
            elif text_masked[j] == ")":
                depth -= 1
                if depth == 0:
                    expr_end = j
                    break
        if expr_end is None:
            raise AssertionError("unbalanced #[cfg(...)] in Rust source (no closing ')'); cannot tell test-only from production items")
        # Parse the original slice (same indices as masked): masked text
        # blanks string literals, which would drop cfg values entirely.
        _expr = text[m.end() : expr_end]
        _toks = _cfg_tokens(_expr)
        if _toks is None:
            raise AssertionError(f"unparseable #[cfg({_expr.strip()})] in Rust source; cannot tell test-only from production items")
        # F-59: indeterminate cfg (unknown atoms) is fail-closed by
        # refusing to inventory: keeping/excising it would make counts
        # depend on the build's features/platform rather than source.
        try:
            _val, _consumed = _cfg_parse(_toks, 0)
        except (IndexError, RecursionError, ValueError) as _exc:
            raise AssertionError(f"unparseable #[cfg({_expr.strip()})] in Rust source; cannot tell test-only from production items") from _exc
        if _consumed != len(_toks):
            raise AssertionError(f"unparseable #[cfg({_expr.strip()})] in Rust source; cannot tell test-only from production items")
        if _val is None:
            raise AssertionError(f"indeterminate #[cfg({_expr.strip()})] in Rust source depends on unknown cfg atoms (features/platform) under test=False; make it provably production/test-only instead of guessing its extent")
        if _val is False:
            starts.append(m.start())
    for m in re.finditer(r"\bcfg_attr\s*\(", text_masked):
        _depth, _end = 0, None
        for j in range(m.end() - 1, len(text_masked)):
            if text_masked[j] == "(":
                _depth += 1
            elif text_masked[j] == ")":
                _depth -= 1
                if _depth == 0:
                    _end = j
                    break
        if _end is None:
            raise AssertionError("unbalanced cfg_attr(...) in Rust source; cannot inventory macro-expanded items")
        _ctoks = _cfg_tokens(text[m.end() : _end])
        if _ctoks is None or "test" in _ctoks:
            raise AssertionError(f"cfg_attr with a test/unparseable condition in Rust source hides macro-expanded code from this inventory: cfg_attr({text[m.end():_end].strip()[:80]}...)")
    starts += [m.start() for m in re.finditer(r"\bmod\s+tests\s*\{", text_masked)]
    prod, masked, spans = list(text), list(text_masked), []
    for start in sorted(starts):
        if any(a <= start < b for a, b in spans):
            continue
        brace, semi = text_masked.find("{", start), text_masked.find(";", start)
        if semi != -1 and (brace == -1 or semi < brace):
            end = semi + 1
        elif brace == -1:
            raise AssertionError(f"#[cfg(test)]/mod tests item at offset {start} has no '{{' or ';' body to excise; refusing to guess its extent")
        else:
            depth, end, i = 0, len(text), brace
            while i < len(text_masked):
                if text_masked[i] == "{":
                    depth += 1
                elif text_masked[i] == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
                i += 1
            if depth != 0:
                raise AssertionError(f"unbalanced braces in #[cfg(test)]/mod tests item at offset {start}; refusing to excise to end of file")
        spans.append((start, end))
        for j in range(start, end):
            if prod[j] != "\n":
                prod[j] = " "
            if masked[j] != "\n":
                masked[j] = " "
    return "".join(prod), "".join(masked)


def rust_routes() -> set[tuple[str, str]]:
    # Production registrations only, across every Rust source file of the
    # gsd-server crate: a router built in any other module/file (then
    # merged, nested, or returned/assigned directly) must be inventoried
    # here, not hidden from the counts by living outside lib.rs. Per
    # file, test-only items/blocks are excised from the *masked* text
    # (see _rust_production), so a `#[cfg(test)]` mentioned inside a
    # string/comment cannot excise production code and production code
    # after a closed test module is inventoried again.
    files = sorted((ROOT / "crates/gsd-server/src").rglob("*.rs"))
    if RUST_LIB not in files:
        raise AssertionError(f"Rust route inventory did not include {RUST_LIB}")
    prod_parts, masked_parts = [], []
    for path in files:
        text = path.read_text()
        _prod, _masked = _rust_production(text, _rust_masked(text))
        prod_parts.append(_prod)
        masked_parts.append(_masked)
    prod = "\n".join(prod_parts)
    masked = "\n".join(masked_parts)
    # F-67: include!/build.rs-generated code compiles routes no scanned
    # *.rs file contains; fail closed instead of trusting file enumeration.
    if re.search(r"\binclude(?:_str|_bytes)?\s*!", masked):
        raise AssertionError("unparsed include!/include_str!/include_bytes! in Rust source hides routes from this inventory; register routes with .route(...) in a scanned crate source file")
    if (ROOT / "crates/gsd-server/build.rs").exists() or list((ROOT / "crates/gsd-server").rglob("*.inc")):
        raise AssertionError("unparsed build.rs/.inc generated code in crates/gsd-server hides routes from this inventory; register routes with .route(...) in a scanned crate source file")
    # F-2: #[path = "../extra.rs"] mod extra; loads a .rs file outside
    # src/**/*.rs (e.g. at the crate root) that this inventory never
    # masks/scans, yet `extra::add(r)` in the served builder registers
    # routes with no .route( token in scanned text. Ban the attribute
    # (incl. cfg_attr spellings) and any stray crate-root .rs file.
    if re.search(r"#\s*\[[^\]]*\bpath\s*=", masked, re.S):
        raise AssertionError("unparsed #[path = ...] module declaration in Rust source hides routes from this inventory (the pointed-to .rs file is outside crates/gsd-server/src/**/*.rs); declare modules inside src/ and register routes with .route(...) in a scanned crate source file")
    _stray_rs = [p for p in (ROOT / "crates/gsd-server").glob("*.rs") if p.name != "build.rs"]
    if _stray_rs:
        raise AssertionError(f"unparsed Rust source file(s) at the crates/gsd-server root outside src/**/*.rs hide routes from this inventory: {_stray_rs!r}; register routes with .route(...) in a scanned crate source file")
    _hidden = r"(?:route_service|nest_service|fallback_service|route|nest|fallback|merge|routes)"
    # F-68: raw-identifier and aliased-Router spellings of registrations.
    if re.search(rf"\br#\s*{_hidden}\b", masked):
        raise AssertionError("unparsed raw-identifier axum registration (r#route/r#merge/...) hides routes from this inventory; use .route(...) in the served builder")
    if re.search(r"\btype\s+[A-Za-z_]\w*\s*=[^;]*\bRouter\b", masked) or re.search(r"\bRouter\s+as\s+[A-Za-z_]\w*", masked):
        raise AssertionError("unparsed aliased Router type (type/use-as alias) hides UFCS registrations from this inventory; use .route(...) in the served builder")
    # F-60: UFCS in every spelling: plain/aliased/fully-qualified
    # (`R::route`, `axum::routing::route_service`), angle-qualified
    # (`<Router>::route`, `<Router as Trait>::merge`), and turbofish
    # (`Router::<S>::route`), with whitespace/newlines around segments,
    # as a call or a method-value (`let f = Router::merge;`).
    _ufcs = rf"(?:::|>\s*::)\s*(?:<\s*[^;]*>\s*::\s*)?{_hidden}\b"
    if re.search(_ufcs, masked):
        raise AssertionError("unparsed axum UFCS registration (Router::route / Router::route_service / Router::nest / Router::merge / ... call or method-value binding such as `let add = Router::route;`) hides routes from this inventory and is not segment-checked; use .route(...) in the served builder")
    if re.search(r"::\s*router\s*\(", masked):
        raise AssertionError("unparsed axum ::router(...) construction hides routes from this inventory; register them with .route(...) in a scanned crate source file")
    for macro in ("nest", "nest_service", "route_service", "fallback_service", "fallback", "merge", "routes"):
        if re.search(rf"(?:\.\s*{macro}\b|::\s*{macro}\b)", masked):
            raise AssertionError(f"unparsed axum .{macro}/::{macro} registration (call or method-value) hides routes from this inventory")
    if re.search(r"\.\s*route\b(?!\s*\()", masked):
        raise AssertionError("unparsed axum .route method-value binding (not a .route(...) call) hides routes from this inventory; use .route(...) in the served builder")
    if re.search(r"\b(?:route_service|nest_service|fallback_service)\s*\(", masked):
        raise AssertionError("unparsed unqualified axum route_service/nest_service/fallback_service(...) call hides routes from this inventory")
    # Tie the inventory to the value actually served: main.rs passes
    # `<fn>(...)` to axum::serve; only `.route` calls inside that fn, on a
    # chain rooted at `Router::new()` (or a var assigned from it), count.
    # Any other production `.route` (decoy/unrelated receiver) or an
    # iterator/`extend` build inside the served fn fails loudly instead.
    _main_idx = next((i for i, p in enumerate(files) if p.name == "main.rs"), None)
    _serve = re.search(r"axum\s*::\s*serve\s*\(", masked_parts[_main_idx]) if _main_idx is not None else None
    _arg2 = None
    if _serve:
        _rest = masked_parts[_main_idx][_serve.end() :]
        _depth = 0
        for _i, _ch in enumerate(_rest):
            if _ch in "([{":
                _depth += 1
            elif _ch in ")]}":
                if _depth == 0:
                    break
                _depth -= 1
            elif _ch == "," and _depth == 0:
                _arg2 = _rest[_i + 1 :]
                break
    _served = re.match(r"\s*([A-Za-z_]\w*)\s*\(", _arg2) if _arg2 is not None else None
    if not _served:
        raise AssertionError("Rust route inventory: axum::serve argument in main.rs is not a plain builder() call (variable/field/chain serve arguments cannot be inventoried); pass a plain builder function call to axum::serve")
    _fn = re.search(rf"\bfn\s+{re.escape(_served.group(1))}\s*\(", masked)
    _brace = masked.find("{", _fn.end()) if _fn else -1
    if _brace < 0:
        raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} has no body to inventory")
    _depth, _body_end = 0, len(masked)
    for _i in range(_brace, len(masked)):
        _depth += (masked[_i] == "{") - (masked[_i] == "}")
        if _depth == 0:
            _body_end = _i + 1
            break
    _body = masked[_brace:_body_end]
    # F-68: fail closed on any stray registration token: the only allowed
    # occurrence of a hidden name is the inventoried `.route(` call form.
    for _hm in re.finditer(rf"\b{_hidden}\b", masked):
        if _hm.group(0) == "route" and masked[: _hm.start()].rstrip().endswith(".") and masked[_hm.end() :].lstrip().startswith("("):
            continue
        raise AssertionError(f"unparsed axum registration token {_hm.group(0)!r} hides routes from this inventory; use .route(...) in the served builder")
    if re.search(r"\.\s*(extend|collect|into_iter)\s*\(", _body):
        raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} builds routes via extend/collect/into_iter, which this inventory cannot tie to literal .route(...) calls")
    # F-20: a helper call inside the builder (`extra::add(r)`, `add(r)`,
    # a nested `fn helper(r) { other::add(r) }`) can register routes with
    # no .route token in the builder. Only inventoried calls may appear:
    # Router::new, .route/.layer/.with_state chains, verb handlers, and
    # the builder's own config/state plumbing.
    if re.search(r"\bfn\s+[A-Za-z_]\w*\s*(?:<[^>]*>)?\s*\(", _body):
        raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} defines a nested helper fn, which can register routes outside the inventoried .route(...) chain; inline routes with .route(...) in the builder")
    _verb_calls = {"get", "post", "put", "delete", "patch", "head", "options", "trace", "connect", "any"}
    _allowed_methods = _verb_calls | {"route", "layer", "with_state", "validate", "expect", "is_some", "clone", "on"}
    for _cm in re.finditer(r"(?:([A-Za-z_]\w*(?:::[A-Za-z_]\w*)+)|\.\s*([A-Za-z_]\w*)|(?<![\w.:>])([A-Za-z_]\w*))\s*\(", _body):
        _qual, _meth, _bare = _cm.group(1), _cm.group(2), _cm.group(3)
        if _qual:
            if _qual.endswith("Router::new") or _qual.split("::")[-1] in ("from_fn_with_state", "from_fn"):
                continue
            # Plain value constructors for builder state (shared counters,
            # admission semaphore): they take no Router and cannot register
            # routes, unlike helper calls that receive the builder.
            if _qual in ("Arc::new", "Arc::clone", "Semaphore::new", "Metrics::default"):
                continue
            raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} calls helper {_qual!r}(...), which can register routes outside the inventoried .route(...) chain; register routes with .route(...) in the builder")
        if _meth:
            if _meth not in _allowed_methods:
                raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} calls .{_meth}(...), which this inventory cannot tie to literal .route(...) calls")
        elif _bare and _bare not in _verb_calls and _bare not in ("if", "while", "match", "return", "Some", "Ok"):
            raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} calls helper {_bare!r}(...), which can register routes outside the inventoried .route(...) chain; register routes with .route(...) in the builder")
    _roots = re.findall(r"([A-Za-z_]\w*)\s*=\s*(?:[A-Za-z_]\w*\s*::\s*)*Router\s*::\s*new\s*\(\s*\)", _body)
    if not _roots:
        raise AssertionError(f"Rust route inventory: served builder {_served.group(1)!r} never roots a Router::new() chain to inventory")
    routes: set[tuple[str, str]] = set()
    for m in re.finditer(r"\.\s*route\s*\(", masked):
        if not (_brace <= m.start() < _body_end):
            raise AssertionError("Rust .route(...) outside the builder passed to axum::serve is not inventoried (decoy/unserved route); register it in the served builder chain")
        _seg = masked[max(masked.rfind(";", _brace, m.start()), masked.rfind("{", _brace, m.start()), masked.rfind("}", _brace, m.start())) + 1 : m.start()]
        if not (re.search(r"Router\s*::\s*new\s*\(", _seg) or any(re.search(rf"\b{re.escape(v)}\b", _seg) for v in _roots)):
            raise AssertionError(f"Rust .route(...) not chained from Router::new()/served variable in {_served.group(1)!r} cannot be inventoried as a served route: {_seg.strip()[-80:]!r}")
        args = _balanced_args(prod, m.end() - 1)
        masked_args = masked[m.end() - 1 + 1 : m.end() - 1 + 1 + len(args)]
        path = re.match(r'\s*(?:[bc]?"((?:\\.|[^"\\])*)"|(?:br|cr|r)(#+)"(.*?)\"\2|(?:br|cr|r)"([^"]*)")\s*,', args, re.S)
        if not path:
            raise AssertionError(f"Rust route without a literal path (cannot inventory): .route({args[:80]}...)")
        route_path = next(g for g in (path.group(1), path.group(3), path.group(4)) if g is not None)
        # Every verb call in the handler argument counts: direct get(h),
        # post(handler), chaining such as get(h).post(h2)/.options(h3)/
        # .head(h4)/.trace(h5), and .on(Method::TRACE, h) each register.
        # F-75: _VERBS now includes head|options|trace; on/Method:: and
        # any(...) forms below are inventoried or rejected, not missed.
        _handler = masked_args[path.end() :]
        verbs = re.findall(rf"\b{_VERBS}\s*\(", _handler)
        _on_methods = re.findall(r"(?:Method|MethodFilter)\s*::\s*([A-Za-z_]\w*)", _handler)
        if re.search(r"\bon\s*\(", _handler):
            if not _on_methods:
                raise AssertionError(f"Rust .route({route_path!r}, ...) has unparseable .on(...) handler (expected .on(Method::<VERB>, ...)) that cannot be inventoried: {args[:80]}")
            verbs.extend(_on_methods)
        elif _on_methods:
            raise AssertionError(f"Rust .route({route_path!r}, ...) has unparseable Method:: handler outside .on(...) that cannot be inventoried: {args[:80]}")
        if re.search(r"\bany\s*\(", _handler):
            verbs.append("any")
        if not verbs:
            raise AssertionError(f"Rust .route({route_path!r}, ...) has no get/post/... handler to inventory: {args[:80]}")
        for verb in verbs:
            _add_route(routes, (verb.upper(), _canon(route_path, "/v1")))
    return routes


# Routes both surfaces intentionally expose (canonical form). Adding or
# removing a shared route must update this set deliberately.
SHARED = {
    ("GET", "/health"),
    ("GET", "/projects"),
    ("DELETE", "/projects/:p"),
    ("POST", "/projects/:p/threads"),
    ("POST", "/projects/:p/threads/:p/messages"),
    ("GET", "/projects/:p/threads/:p/messages/:p/result"),
    ("DELETE", "/projects/:p/threads/:p"),
    ("GET", "/projects/:p/circuit"),
    ("POST", "/projects/:p/circuit/reset"),
}

# Phoenix-only asymmetries: canonical route -> reason it has no Rust mirror.
PHOENIX_ONLY_ALLOWLIST = {
    ("GET", "/version"): "NIF wire-version handshake (Boot swarm.nif.v1) surfaced over HTTP; Rust exposes no version route",
    ("GET", "/tasks"): "task-store read served from the Python store; Rust swarm surface is dispatch/transition, not store listing",
    ("GET", "/tasks/:p/history"): "task-store history read; no Rust HTTP mirror",
    ("GET", "/polling-hits"): "U11 polling deprecation hit-counter (HITL-11 removal proof); Phoenix-only by design",
    ("GET", "/hitl/queue"): "HITL ledger queue read (Python ledger); Rust swarm surface has no HITL routes",
    ("POST", "/hitl/queue/:p/answer"): "HITL ledger answer write; Rust swarm surface has no HITL routes",
    ("POST", "/projects"): "project creation via Phoenix ProjectSupervisor; Rust HTTP surface lists/deletes only",
    ("GET", "/projects/:p/workpool"): "Phoenix workpool/circuit summary joining NIF + supervisor state; no Rust HTTP mirror",
    ("GET", "/project-runtimes"): "Phoenix ProjectSupervisor runtime listing; no Rust HTTP mirror",
    ("GET", "/projects/:p/polling-hits"): "project-scoped form of the U11 polling hit-counter; Phoenix-only by design",
    ("GET", "/projects/:p/status"): "Phoenix ProjectSupervisor lifecycle status; no Rust HTTP mirror",
    ("POST", "/projects/:p/pause"): "Phoenix ProjectSupervisor pause; no Rust HTTP mirror",
    ("POST", "/projects/:p/resume"): "Phoenix ProjectSupervisor resume; no Rust HTTP mirror",
    ("POST", "/projects/:p/stop"): "Phoenix ProjectSupervisor stop; no Rust HTTP mirror",
    ("WS", "/socket"): "U11 loop.transition Phoenix Channel streaming; Rust surface is HTTP-only",
}

# Rust-only asymmetries: canonical route -> reason it has no Phoenix mirror.
RUST_ONLY_ALLOWLIST = {
    ("GET", "/ready"): "Rust readiness probe distinct from liveness /health; Phoenix folds degraded state into /health + NativeGuard",
    ("GET", "/metrics"): "Rust admission counters (admitted/rejected/in_flight); Phoenix exposes telemetry events, not an HTTP metrics route",
    ("POST", "/threads"): "Rust unscoped single-pool thread route; Phoenix is always project-scoped",
    ("POST", "/threads/:p/messages"): "Rust unscoped single-pool submit; Phoenix is always project-scoped",
    ("GET", "/threads/:p/messages/:p/result"): "Rust unscoped single-pool result poll; Phoenix is always project-scoped (and U11-deprecated behind /polling-hits)",
    ("DELETE", "/threads/:p"): "Rust unscoped single-pool thread delete; Phoenix is always project-scoped",
    ("POST", "/swarm/tasks/:p/transition"): "Rust SwarmSurface direct task transition; Phoenix task reads go through the Python store",
    ("POST", "/swarm/dispatch"): "Rust SwarmSurface dispatch, registered only when swarm.is_some() (conditional); no Phoenix HTTP mirror",
    ("GET", "/swarm/tasks/:p"): "Rust SwarmSurface task read, registered only when swarm.is_some() (conditional); Phoenix reads tasks from the Python store",
}


def test_route_inventories_enumerated():
    phx, rs = phoenix_routes(), rust_routes()
    # Pinned inventory sizes: a route added on either side must be classified
    # below (shared, or an allowlist entry with a reason) deliberately.
    assert len(phx) == 24, sorted(phx)
    assert len(rs) == 18, sorted(rs)


def test_shared_routes_pinned_exactly():
    assert phoenix_routes() & rust_routes() == SHARED


def test_phoenix_only_deltas_all_allowlisted():
    deltas = phoenix_routes() - rust_routes()
    unexplained = deltas - PHOENIX_ONLY_ALLOWLIST.keys()
    assert not unexplained, f"unexplained Phoenix-only routes: {sorted(unexplained)}"
    stale = PHOENIX_ONLY_ALLOWLIST.keys() - deltas
    assert not stale, f"stale Phoenix-only allowlist entries: {sorted(stale)}"


def test_rust_only_deltas_all_allowlisted():
    deltas = rust_routes() - phoenix_routes()
    unexplained = deltas - RUST_ONLY_ALLOWLIST.keys()
    assert not unexplained, f"unexplained Rust-only routes: {sorted(unexplained)}"
    stale = RUST_ONLY_ALLOWLIST.keys() - deltas
    assert not stale, f"stale Rust-only allowlist entries: {sorted(stale)}"


def test_allowlist_reasons_present():
    for route, reason in {**PHOENIX_ONLY_ALLOWLIST, **RUST_ONLY_ALLOWLIST}.items():
        assert reason.strip(), route


def test_code_only_blanks_charlists_sigils_and_char_literals():
    assert re.findall(r"\b(?:do|end)\b", _code_only("x = 'do # end' do  # end")) == ["do"]
    assert re.findall(r"\b(?:do|end)\b", _code_only('x = ~s/do # end/ y = ~c"end" do')) == ["do"]
    assert re.findall(r"\b(?:do|end)\b", _code_only("x = ~s(do (end)) do")) == ["do"]
    assert "#" not in _code_only("x = ?# do  # do")
    assert re.findall(r"\b(?:do|end)\b", _code_only('x = "do # end" do')) == ["do"]


def test_rust_masked_and_balanced_args_skip_literals_and_comments():
    src = 'let a = ".nest( )"; let b = r#")"#; let c = \'"\'; // .nest(\n .route("/x", get(h))'
    masked = _rust_masked(src)
    assert len(masked) == len(src)
    assert ".nest" not in masked and ".route" in masked
    assert _balanced_args('f(r#")"# , \'(\', get(h))', 1) == 'r#")"# , \'(\', get(h)'
    assert _balanced_args('f(")", /* ) */ get(h))', 1) == '")", /* ) */ get(h)'


def test_code_only_underscore_delimited_sigil():
    assert re.findall(r"\b(?:do|end)\b", _code_only("x = ~s_do # end_ do")) == ["do"]


def test_rust_production_resumes_after_closed_test_module():
    src = '#[cfg(test)] mod tests { fn t() { .route("/evil", get(h)); } }\n.route("/real", get(h))\n#[cfg(test)] fn helper() { .route("/evil2", get(h)); }\n.route("/real2", get(h))'
    prod, masked = _rust_production(src, _rust_masked(src))
    assert len(prod) == len(src) == len(masked)
    assert "/evil" not in prod and "/evil2" not in prod
    assert "/real" in prod and "/real2" in prod and masked.count(".route") == 2


def _patched_routes(monkeypatch, tmp_path, router_text, endpoint_text):
    import sys
    router, endpoint = tmp_path / "router.ex", tmp_path / "endpoint.ex"
    router.write_text(router_text)
    endpoint.write_text(endpoint_text)
    monkeypatch.setattr(sys.modules[__name__], "ROUTER", router)
    monkeypatch.setattr(sys.modules[__name__], "ENDPOINT", endpoint)


def test_phoenix_do_keyword_midline_macro_raises(monkeypatch, tmp_path):
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  if true, do: get "/evil", C, :x\nend\n', "defmodule E do\n  plug SwarmControl.Router\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "mid-line" in str(e)
    else:
        raise AssertionError("do: mid-line route was not rejected")


def test_endpoint_unknown_plug_raises(monkeypatch, tmp_path):
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', "defmodule E do\n  plug EvilRouter\n  plug SwarmControl.Router\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "plug" in str(e)
    else:
        raise AssertionError("unknown endpoint plug was not rejected")


def test_phoenix_parenthesized_scope_and_verb_raise(monkeypatch, tmp_path):
    for router_text in ('defmodule X do\n  (scope "/evil" do\n    get "/health", C, :x\n  end\nend\n', 'defmodule X do\n  (get "/evil", C, :x)\nend\n'):
        _patched_routes(monkeypatch, tmp_path, router_text, "defmodule E do\n  plug SwarmControl.Router\nend\n")
        try:
            phoenix_routes()
        except AssertionError as e:
            assert "mid-line" in str(e)
        else:
            raise AssertionError("parenthesized Phoenix route/scope was not rejected")


def test_endpoint_multiline_plug_raises(monkeypatch, tmp_path):
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', "defmodule E do\n  plug(\n    ExtraRouter\n  )\n  plug SwarmControl.Router\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "plug" in str(e)
    else:
        raise AssertionError("multi-line endpoint plug was not rejected")


def test_extra_module_use_paren_plug_router_raises(monkeypatch, tmp_path):
    import sys
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    lib = tmp_path / "elixir/swarm_control/lib"
    lib.mkdir(parents=True)
    (lib / "extra.ex").write_text("defmodule Evil do\n  use(\n    Plug.Router\n  )\nend\n")
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', "defmodule E do\n  plug SwarmControl.Router\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "outside router.ex" in str(e)
    else:
        raise AssertionError("use(Plug.Router) extra module was not rejected")


def test_rust_production_keeps_cfg_true_when_not_test():
    src = '#[cfg(any(not(test), test))] fn add_extra(r: Router) -> Router { r.route("/admin", post(h)) }\n#[cfg(all(test, unix))] fn b() { .route("/drop", get(h)); }\n#[cfg(not(test))] fn c() { .route("/keep2", get(h)); }'
    prod, masked = _rust_production(src, _rust_masked(src))
    assert "/admin" in prod and "/keep2" in prod
    assert "/drop" not in prod
    assert masked.count(".route") == 2
    # F-59: indeterminate cfg (unknown atoms, here `unix`) is refused.
    for expr in ("any(test, unix)", 'feature = "x"', 'not(feature = "x")', 'any(test, feature = "x")'):
        try:
            _rust_production(f'#[cfg({expr})] fn a() {{ .route("/x", get(h)); }}', _rust_masked(f'#[cfg({expr})] fn a() {{ .route("/x", get(h)); }}'))
        except AssertionError as e:
            assert "indeterminate" in str(e)
        else:
            raise AssertionError(f"indeterminate cfg was not rejected: {expr}")


def test_rust_production_cfg_string_values_are_not_bare_test():
    # F-47: a quoted cfg value is one opaque token, never the bare `test`
    # atom, so it cannot leak a False that excises production code;
    # unknown features stay (fail closed), while all(test, ...) still
    # excises regardless of the feature value.
    assert _cfg_provably_false('feature = "test"') is False
    assert _cfg_provably_false('all(feature = "x test", unix)') is False
    assert _cfg_provably_false('any(not(feature = "test"), test)') is False
    assert _cfg_provably_false('all(test, feature = "x")') is True
    # F-59: unknown-feature cfgs are indeterminate (None) and refused
    # rather than kept; only provably-false all(test, ...) excises.
    src = '#[cfg(all(test, feature = "x"))] fn d() { .route("/drop-all-test", get(h)); }\n.route("/keep", get(h))'
    prod, masked = _rust_production(src, _rust_masked(src))
    assert "/drop-all-test" not in prod and "/keep" in prod
    assert masked.count(".route") == 1
    for expr in ('feature = "test"', 'all(feature = "x test", unix)'):
        s = f'#[cfg({expr})] fn a() {{ .route("/x", get(h)); }}'
        try:
            _rust_production(s, _rust_masked(s))
        except AssertionError as e:
            assert "indeterminate" in str(e)
        else:
            raise AssertionError(f"indeterminate cfg was not rejected: {expr}")


def test_code_only_question_char_literals_do_not_desync():
    assert re.findall(r"\b(?:do|end)\b", _code_only('x = ?" do')) == ["do"]
    assert re.findall(r"\b(?:do|end)\b", _code_only("x = ?' do")) == ["do"]
    assert re.findall(r"\b(?:do|end)\b", _code_only("x = ?  do")) == ["do"]


def test_phoenix_heredoc_spanning_scope_lines_and_unterminated_literal(monkeypatch, tmp_path):
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  @doc """\n  get "/evil", C, :x\n  do end\n  """\n  get "/health", C, :x\nend\n', "defmodule E do\n  plug SwarmControl.Router\nend\n")
    assert ("GET", "/health") in phoenix_routes()
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  x = "unterminated\n  get "/evil", C, :x\nend\n', "defmodule E do\n  plug SwarmControl.Router\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "unterminated" in str(e)
    else:
        raise AssertionError("unterminated literal spanning lines was not rejected")


def test_endpoint_capture_plug_raises(monkeypatch, tmp_path):
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', "defmodule E do\n  plug &ExtraRouter.call/2\n  plug SwarmControl.Router\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "plug" in str(e)
    else:
        raise AssertionError("capture plug &ExtraRouter.call/2 was not rejected")
    # F-58: captures of allowed modules and variable captures raise too.
    for plug_line in ("plug &Plug.RequestId.call/2", "plug &Plug.RequestId.evil/2", "plug &req.call/2", "plug Plug.RequestId.call/2", "plug {&SwarmControl.Router.call/2, []}"):
        _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', f"defmodule E do\n  {plug_line}\n  plug SwarmControl.Router\nend\n")
        try:
            phoenix_routes()
        except AssertionError as e:
            assert "plug" in str(e)
        else:
            raise AssertionError(f"capture/dotted plug was not rejected: {plug_line}")


def test_endpoint_second_plug_router_module_raises(monkeypatch, tmp_path):
    # F-58: a second Plug.Router module inside endpoint.ex itself.
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', "defmodule E do\n  use Phoenix.Endpoint, otp_app: :x\n  plug SwarmControl.Router\nend\ndefmodule Extra do\n  use Plug.Router\n  get \"/evil\", C, :x\nend\n")
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "plug" in str(e) or "module" in str(e) or "router" in str(e).lower()
    else:
        raise AssertionError("second Plug.Router module in endpoint.ex was not rejected")


def test_rust_production_unbalanced_cfg_and_cfg_attr_test_raise():
    for src in ('#[cfg(test fn a() { .route("/x", get(h)); }', '#[cfg_attr(test, path = "x.rs")] fn a() { .route("/x", get(h)); }'):
        try:
            _rust_production(src, _rust_masked(src))
        except AssertionError:
            pass
        else:
            raise AssertionError(f"unparseable/test cfg_attr was not rejected: {src}")


def test_phoenix_contributor_macro_and_import_raise(monkeypatch, tmp_path):
    import sys
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    lib = tmp_path / "elixir/swarm_control/lib"
    lib.mkdir(parents=True)
    (lib / "helper.ex").write_text('defmodule Helper do\n  defmacro admin_route(p) do\n    quote do\n      get "/admin", C, :x\n    end\n  end\nend\n')
    for router_text in ('defmodule X do\n  admin_route "/admin"\nend\n', 'defmodule X do\n  Helper.admin_route "/admin"\nend\n', 'defmodule X do\n  import Helper\n  admin_route "/admin"\nend\n'):
        _patched_routes(monkeypatch, tmp_path, router_text, "defmodule E do\n  plug SwarmControl.Router\nend\n")
        try:
            phoenix_routes()
        except AssertionError as e:
            assert "macro" in str(e) or "import" in str(e)
        else:
            raise AssertionError(f"contributor macro/import was not rejected: {router_text!r}")


def test_endpoint_socket_variable_multiline_interpolated_raise(monkeypatch, tmp_path):
    import sys
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    _sockdir = tmp_path / "elixir/swarm_control/lib/swarm_control"
    _sockdir.mkdir(parents=True)
    (_sockdir / "socket.ex").write_text("defmodule SwarmControl.Channels.UserSocket do\n  use Phoenix.Socket\n  channel \"loop:transitions\", SwarmControl.Channels.LoopTransitionChannel\nend\n")
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', "defmodule E do\n  socket \"/socket\", SwarmControl.Channels.UserSocket\n  plug SwarmControl.Router\nend\n")
    assert ("WS", "/socket") in phoenix_routes()
    for ep in ("defmodule E do\n  socket @path, X\n  plug SwarmControl.Router\nend\n", "defmodule E do\n  socket\n    \"/admin\", X\n  plug SwarmControl.Router\nend\n", 'defmodule E do\n  socket "/#{x}", X\n  plug SwarmControl.Router\nend\n'):
        _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', ep)
        try:
            phoenix_routes()
        except AssertionError:
            pass
        else:
            raise AssertionError(f"unparsed socket form was not rejected: {ep!r}")


def _patched_rust(monkeypatch, tmp_path, lib_text):
    import sys
    src = tmp_path / "crates/gsd-server/src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "main.rs").write_text("fn main() { axum::serve(l, builder()); }\n")
    (src / "lib.rs").write_text(lib_text)
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    monkeypatch.setattr(sys.modules[__name__], "RUST_LIB", src / "lib.rs")


def test_rust_include_buildrs_alias_and_raw_route_raise(monkeypatch, tmp_path):
    _patched_rust(monkeypatch, tmp_path, 'pub fn builder() -> Router { let app = Router::new().route("/health", get(h)); app }\n')
    assert rust_routes() == {("GET", "/health")}
    for lib_text in (
        'pub fn builder() -> Router { include!("extra.inc"); let app = Router::new().route("/health", get(h)); app }\n',
        'type R = Router;\npub fn builder() -> Router { let app = R::new().route("/admin", post(h)); app }\n',
        'pub fn builder() -> Router { let app = Router::new().r#route("/admin", post(h)); app }\n',
        'pub fn builder() -> Router { let app = <Router as Trait>::route("/admin", post(h)); app }\n',
    ):
        _patched_rust(monkeypatch, tmp_path, lib_text)
        try:
            rust_routes()
        except AssertionError:
            pass
        else:
            raise AssertionError(f"hidden Rust registration was not rejected: {lib_text!r}")
    _patched_rust(monkeypatch, tmp_path, 'pub fn builder() -> Router { let app = Router::new().route("/health", get(h)); app }\n')
    (tmp_path / "crates/gsd-server/build.rs").write_text("fn main() {}\n")
    try:
        rust_routes()
    except AssertionError as e:
        assert "build.rs" in str(e)
    else:
        raise AssertionError("build.rs generated code was not rejected")


def test_router_unknown_and_local_plug_raises(monkeypatch, tmp_path):
    for router_text in ('defmodule X do\n  pipeline :api do\n    plug EvilPlug\n  end\n  get "/health", C, :x\nend\n', 'defmodule X do\n  pipeline :api do\n    plug :evil_fun\n  end\n  get "/health", C, :x\nend\n', 'defmodule X do\n  pipeline :api do\n    plug &evil_fun/2\n  end\n  get "/health", C, :x\nend\n'):
        _patched_routes(monkeypatch, tmp_path, router_text, "defmodule E do\n  plug SwarmControl.Router\nend\n")
        try:
            phoenix_routes()
        except AssertionError as e:
            assert "plug" in str(e)
        else:
            raise AssertionError(f"router plug was not rejected: {router_text!r}")


def test_endpoint_multiple_sockets_per_line_raises(monkeypatch, tmp_path):
    _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', 'defmodule E do\n  socket "/socket", X; socket "/evil", Y\n  plug SwarmControl.Router\nend\n')
    try:
        phoenix_routes()
    except AssertionError as e:
        assert "socket" in str(e)
    else:
        raise AssertionError("second socket on one line was not rejected")


def test_rust_head_options_trace_and_on_chaining_inventoried(monkeypatch, tmp_path):
    _patched_rust(monkeypatch, tmp_path, 'pub fn builder() -> Router { let app = Router::new().route("/health", get(h).options(h2).head(h3).on(Method::TRACE, h4)); app }\n')
    assert rust_routes() == {("GET", "/health"), ("OPTIONS", "/health"), ("HEAD", "/health"), ("TRACE", "/health")}
    _patched_rust(monkeypatch, tmp_path, 'pub fn builder() -> Router { let app = Router::new().route("/health", get(h).on(method_var, h2)); app }\n')
    try:
        rust_routes()
    except AssertionError as e:
        assert ".on(" in str(e)
    else:
        raise AssertionError("unparseable .on(...) handler was not rejected")


def test_endpoint_contributor_macro_raises(monkeypatch, tmp_path):
    import sys
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    lib = tmp_path / "elixir/swarm_control/lib"
    lib.mkdir(parents=True)
    (lib / "helper.ex").write_text('defmodule Helper do\n  defmacro evil_plug do\n    quote do\n      plug EvilPlug\n    end\n  end\nend\n')
    for ep in ('defmodule E do\n  evil_plug\n  plug SwarmControl.Router\nend\n', 'defmodule E do\n  Helper.evil_plug\n  plug SwarmControl.Router\nend\n', 'defmodule E do\n  import Helper\n  plug SwarmControl.Router\nend\n', 'defmodule E do\n  use Helper\n  plug SwarmControl.Router\nend\n'):
        _patched_routes(monkeypatch, tmp_path, 'defmodule X do\n  get "/health", C, :x\nend\n', ep)
        try:
            phoenix_routes()
        except AssertionError as e:
            assert "macro" in str(e) or "import" in str(e) or "plug" in str(e)
        else:
            raise AssertionError(f"endpoint contributor macro was not rejected: {ep!r}")
