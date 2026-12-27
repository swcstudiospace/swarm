"""U39: enumerated Phoenix-vs-Rust route diff.

Enumerates both route inventories from source (no running servers):
- Phoenix: ``router.ex`` verbs inside ``scope`` blocks + ``endpoint.ex`` socket.
- Rust: axum ``.route(...)`` registrations in the production part of
  ``crates/gsd-server/src/lib.rs`` (everything before the first ``#[cfg(test)]``;
  the admission-test ``/slow``/``/hang`` routes are test-only and excluded).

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

_VERBS = r"(get|post|delete|put|patch)"


def _canon(path: str) -> str:
    path = re.sub(r":[A-Za-z_]\w*", ":p", path)
    for prefix in ("/api", "/v1"):
        if path == prefix or path.startswith(prefix + "/"):
            return path[len(prefix) :] or "/"
    return path


def phoenix_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    prefix = ""
    for line in ROUTER.read_text().splitlines():
        scope = re.search(r'scope\s+"([^"]*)"', line)
        if scope:
            prefix = scope.group(1)
        verb = re.search(rf"\b{_VERBS}\s+\"([^\"]+)\"", line)
        if verb:
            base = "" if prefix in ("", "/") else prefix.rstrip("/")
            routes.add((verb.group(1).upper(), _canon(base + verb.group(2))))
    for sock in re.finditer(r'socket\s+"([^"]+)"', ENDPOINT.read_text()):
        routes.add(("WS", _canon(sock.group(1))))
    return routes


def rust_routes() -> set[tuple[str, str]]:
    # Production registrations only: stop at the first #[cfg(test)] module.
    prod = RUST_LIB.read_text().split("#[cfg(test)]", 1)[0]
    routes = {
        (m.group(2).upper(), _canon(m.group(1)))
        for m in re.finditer(
            rf'\.route\(\s*"([^"]+)"\s*,\s*{_VERBS}\s*\(', prod, re.S
        )
    }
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
    assert len(phx) == 23, sorted(phx)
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
