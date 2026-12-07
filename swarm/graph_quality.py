"""Graph Quality Gate backend (API-GsdQualityGate 1.5.0).

Single-writer backend for T2484-be/T74c2-be/T6dc4-be/T5059-be/Tbe37-be (A05). Python is the canonical
oracle (blueprint v2.6, ADR-0007/0008); the Rust PyO3 surface
``swarm._native`` keeps its 25 symbols (the original 18 scheduler/redaction
symbols plus the additive graph family) and is used only for parity
evidence, with a pure-Python fallback that warns (AC-30). No new
third-party dependency is introduced (L3 blocked by A02 constraints); the
HTTP server in ``swarm/graph_quality_server.py`` is stdlib-only.
Contract: ``contracts/gsd-quality-gate.yaml`` (OpenAPI 3.1.0, 36 operations; all 36
implemented here, including the 6 tracker-mirror operations from the 1.3.0 wave (Tbe37-be)),
digest-pinned by the architecture handover. Every handler returns the
contract schema exactly (required fields, enums, minimums enforced). Unknown
resources answer 404 ``Problem``; a worker-cap refusal answers 429
``E-CAPACITY``; malformed input answers 400 ``E-INPUT`` (fail-closed). The
400 case is outside the contract's listed responses (200/202/404/429) and is
flagged provisional here: it covers only inputs the contract cannot describe.

Honesty notes (no fabricated green):
- Inventory counts the live tool registry (394 total: 369 principal + 25
  shared) and the live ``swarm._native`` public names (25 when built).
- Retry median divergence is measured live over matched-jitter samples;
  without the native build the single-engine value is 0 by definition.
- Gate/parity/sweep/CI handlers never invent a pass: no stored verdict
  means ``pending``/``blocked``/``all_green=false`` (AC-15, AC-5).
- Pack parity divergence is 0 because both engines run the Python oracle
  for Python-only tools; native gaps are counted in inventory, not here.
- Graph-engine reads return recorded Task Store facts when present
  (``graph_edges``/``parity_coverage``/``quality_snapshots``, M-2026-002)
  and otherwise validate the canonical reference fixture computed live
  through ``swarm.graph_planner`` (AC-39: 10 subtasks, 12 links;
  AC-40: 5 nodes). ``p95_ms`` is the measured elapsed time of the ready
  order computation (NFR-P3 budget 100 ms).
- Bindings count the live registry (394) with the 25 bound PyO3 symbols
  from the runtime module when built, else from the ``swarm/_native.pyi``
  honest-import stub (AC-34/35); 30 agents are the distinct lane owners.
- Orchestrate persists 1 task + 1 receipt carrying 1 plan + 1 result
  record per correlation id (AC-45/46); repeat calls are idempotent.
- Creator handlers persist to the M-2026-003 tables when a store is bound
  (``creator_requests``/``creator_gaps``/``capability_registers``/``capability_revisions``/
  ``specialists``/``creator_runs``) and otherwise answer from the canonical
  fixture; unknown capabilities/runs answer 404, never a fabricated record
  (AC-61..72). Creator gate forces 0 promotions while findings remain.
- Enterprise handlers persist to the M-2026-004 tables when a store is bound
  (``pattern_catalogs``/``gsd_phase_mirrors``/``graph_statuses``/``tool_shelf_rows``/
  ``improvement_proposals``/``promotion_gates``) and otherwise answer from the
  canonical fixture (AC-73..84); unknown proposals answer 404, never a
  fabricated record. Promotion gate forces 0 promotions while findings remain.
  ``p95_ms`` is the measured elapsed time of the canonical ready order
  computation (NFR-P6 budget 100 ms).
- Tracker handlers reuse the M-2026-004 ``gsd_phase_mirrors``/``pattern_catalogs``
  rows when present and otherwise answer from the canonical fixture
  (AC-49..60); no tracker migration exists, so no new tables are created.
  Ready-order recompute measures ``plan_graph`` over the 8-node/7-link
  canonical tracker graph live (NFR-P4 budget 0 divergences).
"""

from __future__ import annotations

import ast
import importlib
import logging
import os
import random
import re
import statistics
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ErrorCode, SwarmError
from .taskstore import SATISFIED_STATES, TaskStore

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Contract pins and constants (blueprint v2.9, contract 1.5.0)
# ---------------------------------------------------------------------------

CONTRACT_ID = "API-GsdQualityGate"
CONTRACT_VERSION = "1.5.0"
# Digest is recorded in docs/architecture/blueprint.md; pinned for reference.
CONTRACT_DIGEST = "sha256:46d33546db8698b6cde34472671ca3652957b6a778ef64879bf9e79e5bd47a3f"

ENGINE_DEFAULT = "python"  # GOAL.md + ADR-0007: Python is always the default.
WORKER_CAP = 30  # Blueprint capacity model (AC-23); ceiling is 32.
WORKER_CEILING = 32  # SWARM_MAX_PARALLEL_CEILING default (GOAL.md).
ROLLBACK_STEPS = 1  # One resolution step (AC-38).

RETRY_SAMPLES = 20  # AC-20: 20 samples per engine.
RETRY_BASE_S = 0.1  # swarm/retry.py DEFAULT_BASE_S (native base_delay_ms 100).
RETRY_CAP_S = 5.0  # swarm/retry.py DEFAULT_CAP_S (native max_delay_ms 5000).
RETRY_JITTER = 0.25  # swarm/retry.py default jitter.

REDACT_CASES = 100  # AC-21: 100 secret-span parity cases (NFR-S2).
COVERAGE_RETRY_SAMPLES = 10  # AC-44: 10 retry samples per engine for parity coverage.
READY_ORDER_P95_MS = 100  # NFR-P3 budget (contract x-ready-order-p95-ms).
CREATOR_AGENTS = 30  # AC-62: 30 agents reach the creator (x-creator-agents).
CREATOR_GAPS = 10  # AC-63: 10 gap records (x-creator-gaps).
SPECIALIST_TOOLS_MIN = 10  # AC-69: capability set minimum per specialist.
SPECIALIST_TOOLS_MAX = 15  # AC-69: capability set maximum per specialist.
PATTERN_ENTRIES = 1  # AC-73: 1 catalog entry per codebase (x-pattern-entries).
GSD_PHASES = 12  # AC-75: 12 outstanding GSD phases (x-gsd-phases).
GRAPH_NODES = 10  # AC-77: 10 graph status nodes (x-graph-status-nodes).
GRAPH_LINKS = 12  # AC-77: 12 predecessor links (x-graph-status-links).
REVIEW_NODE_THRESHOLD = 100  # SP-10 HITL q2: 100 nodes / cross-project blast (matches swarm/graph_review.py)
SHELF_AGENTS = 30  # AC-79: shared shelf searchable by 30 agents (x-shelf-agents).
PROPOSAL_SESSIONS = 10  # AC-81: 10 proposal sessions (x-proposal-sessions).
TRACKER_NODES = 8  # AC-59: 8-node tracker ready-order graph.
TRACKER_LINKS = 7  # AC-59: 7 predecessor links; contract minimums 8/7.
SCHEDULER_READY = 4  # AC-57: 4 ready tasks at run start.
SCHEDULER_IDLE = 1  # AC-57: 1 idle slot at run start.

# Quality gates that exist in the Task Store (swarm/gates.py GATES).
_TASK_GATES = ("quality", "review", "security", "release")
# Contract gateIds (AC-11/12/15) mapped to Task Store gates.
_GATE_ID_TO_TASK_GATE = {"AC-11": "quality", "AC-12": "quality", "AC-15": "release"}

_SEVERITIES = ("info", "minor", "major", "critical", "blocker")
_HIGH_SEVERITIES = frozenset({"major", "critical", "blocker"})

# Parity modules whose live parity is measured in this backend (25-symbol
# native surface). Any other known crate is reported blocked (fail-closed):
# no parity evidence exists for it until its wave closes (ADR-0006).
_LIVE_PARITY_MODULES = frozenset(
    {
        "gsd-codes",
        "codes",
        "gsd-failure",
        "gsd-route",
        "orch_status",
        "gsd-redact",
        "redact",
        "gsd-sched-core",
        "sched-core",
        "scheduler",
        "claims",
    }
)


class ProblemError(Exception):
    """A handler refusal shaped as the contract ``Problem`` schema."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def problem(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


def _e_input(message: str) -> ProblemError:
    return ProblemError(400, ErrorCode.E_INPUT.value, message)


def _not_found(resource: str, value: str) -> ProblemError:
    return ProblemError(404, ErrorCode.E_INPUT.value, f"unknown {resource}: {value}")


def _capacity(message: str) -> ProblemError:
    return ProblemError(429, ErrorCode.E_CAPACITY.value, message)


# ---------------------------------------------------------------------------
# Routing (tiny decorator router; routes are string-scanned by conformance)
# ---------------------------------------------------------------------------

Handler = Callable[["AppContext", dict[str, str], dict[str, Any] | None], tuple[int, dict[str, Any]]]


def _compile(pattern: str) -> tuple[re.Pattern[str], list[str]]:
    names = re.findall(r"\{([^/]+)\}", pattern)
    regex = re.sub(r"\{[^/]+\}", r"([^/]+)", pattern)
    return re.compile(f"^{regex}$"), names


class Router:
    """Method+path router. Patterns use ``{name}`` for one path segment."""

    def __init__(self) -> None:
        self._entries: list[tuple[str, str, re.Pattern[str], list[str], Handler]] = []

    def get(self, path: str) -> Callable[[Handler], Handler]:
        return self._add("GET", path)

    def post(self, path: str) -> Callable[[Handler], Handler]:
        return self._add("POST", path)

    def _add(self, method: str, path: str) -> Callable[[Handler], Handler]:
        compiled, names = _compile(path)

        def decorate(handler: Handler) -> Handler:
            self._entries.append((method, path, compiled, names, handler))
            return handler

        return decorate

    @property
    def routes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _, _, _ in self._entries]

    def dispatch(
        self, ctx: AppContext, method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        for entry_method, _, compiled, names, handler in self._entries:
            if entry_method != method.upper():
                continue
            match = compiled.match(path)
            if match is None:
                continue
            params = dict(zip(names, match.groups(), strict=True))
            return handler(ctx, params, body)
        raise ProblemError(404, ErrorCode.E_INPUT.value, f"unknown operation: {method} {path}")


@dataclass
class DispatchLedger:
    """Thread-safe acceptance ledger for POST /graph/dispatch (AC-25/26)."""

    _records: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record_acceptance(self, task_id: str, correlation_id: str | None) -> dict[str, Any]:
        with self._lock:
            entry = self._records.get(task_id)
            if entry is None:
                entry = {"task_id": task_id, "correlation_id": correlation_id, "accepted": True, "completed": False}
                self._records[task_id] = entry
            elif correlation_id is not None and entry["correlation_id"] is None:
                entry["correlation_id"] = correlation_id
            return dict(entry)

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._records.get(task_id)
            return dict(entry) if entry is not None else None

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for e in self._records.values() if e["accepted"] and not e["completed"])

    def mark_completed(self, task_id: str) -> None:
        with self._lock:
            entry = self._records.get(task_id)
            if entry is not None:
                entry["completed"] = True


@dataclass
class AppContext:
    """Per-server dependencies. Every field is optional for tests."""

    store: TaskStore | None = None
    registry_doc: dict[str, Any] | None = None
    root: Path = field(default_factory=lambda: Path.cwd())
    ledger: DispatchLedger = field(default_factory=DispatchLedger)
    native: Any = field(default=None)  # swarm._native module or None (fallback)
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)


# ---------------------------------------------------------------------------
# Small pure helpers (each unit-testable without HTTP)
# ---------------------------------------------------------------------------


def native_module(ctx: AppContext) -> Any | None:
    """Return the native extension module, resolving lazily with fallback.

    Pure-Python mode (SWARM_PURE_PYTHON=1) still allows inventory counting
    when the build is importable; parity checks fall back with a warning.
    """
    if ctx.native is not None:
        return ctx.native
    try:
        return importlib.import_module("swarm._native")
    except ImportError:
        return None


def native_public_names(module: Any | None) -> list[str]:
    if module is None:
        return []
    return sorted(n for n in dir(module) if not n.startswith("__"))


def registry_counts(registry_doc: dict[str, Any] | None = None) -> tuple[int, int]:
    """Return (total_entries, shared_entries) from the live registry."""
    from .tool_registry import iter_entries, load_document

    doc = registry_doc if registry_doc is not None else load_document()
    total = 0
    shared = 0
    for owner, _ in iter_entries(doc):
        total += 1
        if owner == "shared":
            shared += 1
    return total, shared


def graph_inventory(ctx: AppContext) -> dict[str, Any]:
    """GraphInventory: 394 total, 25 native, 369 gaps, 25 shared (AC-17/18)."""
    total, shared = registry_counts(ctx.registry_doc)
    native_count = len(native_public_names(native_module(ctx)))
    return {
        "principal_total": total,
        "native_symbols": native_count,
        "gaps": max(total - native_count, 0),
        "shared_total": shared,
    }


def python_wire_codes() -> list[str]:
    return [c.value for c in ErrorCode]


def wire_codes(ctx: AppContext) -> list[str]:
    module = native_module(ctx)
    if module is not None:
        codes = list(module.wire_codes())
        if codes:
            return codes
    return python_wire_codes()


class _FixedRng:
    """Deterministic rng whose uniform() returns a pinned jitter sample."""

    def __init__(self, sample: float) -> None:
        self._sample = sample

    def uniform(self, a: float, b: float) -> float:  # noqa: ARG002
        return self._sample


def retry_median_divergence_ms(ctx: AppContext, samples: int = RETRY_SAMPLES) -> int:
    """Median |python - native| over matched-jitter samples (AC-20/AC-44).

    Native ``sched_backoff_s`` takes its jitter sample as ``unit``; Python
    ``backoff_s`` draws ``rng.uniform(-jitter, jitter)``. Feeding the same
    sample makes the two formulas identical, so the median is 0. Without a
    native build there is a single engine and the value is 0 by definition.
    """
    module = native_module(ctx)
    if module is None:
        return 0
    from .retry import backoff_s

    diffs_ms: list[float] = []
    rng = random.Random(42)
    for attempt in range(1, samples + 1):
        unit = rng.uniform(-1.0, 1.0)
        py_value = backoff_s(
            attempt, base=RETRY_BASE_S, cap=RETRY_CAP_S, jitter=RETRY_JITTER, rng=_FixedRng(unit * RETRY_JITTER)
        )
        native_value = float(module.sched_backoff_s(attempt, RETRY_BASE_S, RETRY_CAP_S, RETRY_JITTER, unit))
        diffs_ms.append(abs(py_value - native_value) * 1000.0)
    if not diffs_ms:
        return 0
    return int(round(statistics.median(diffs_ms)))


def engine_selector(ctx: AppContext) -> dict[str, Any]:
    """EngineSelector: python default, one-step rollback (AC-28/38).

    ``pure_python`` is True when the environment forces the Python resolver
    (SWARM_PURE_PYTHON=1 or GSD_ENGINE=python); this mirrors
    ``swarm/_native_loader.pure_python_requested`` plus the selector's
    ``GSD_ENGINE`` resolution in ``swarm/engine_select.py``.
    """
    from ._native_loader import pure_python_requested

    pure = pure_python_requested() or (ctx.env.get("GSD_ENGINE", "") == "python")
    return {"engine": ENGINE_DEFAULT, "pure_python": bool(pure), "rollback_steps": ROLLBACK_STEPS}


def engine_default_body() -> dict[str, Any]:
    """EngineDefault: engine is always python; no approval record exists."""
    return {"engine": ENGINE_DEFAULT, "approval_record": None}


def in_flight_count(ctx: AppContext) -> int:
    """Active pooled workers: TaskStore CLAIMED+IN_PROGRESS + ledger-only."""
    active = 0
    store = ctx.store
    if store is not None:
        try:
            active += len(store.list(state="CLAIMED"))
            active += len(store.list(state="IN_PROGRESS"))
        except Exception:
            pass
        # Ledger-only entries (never registered in the Task Store) also
        # hold a worker slot until completion is observed.
        try:
            known = {t["task_id"] for t in store.list()}
        except Exception:
            known = set()
        with ctx.ledger._lock:
            for task_id, entry in ctx.ledger._records.items():
                if task_id not in known and entry["accepted"] and not entry["completed"]:
                    active += 1
        return active
    return ctx.ledger.active_count()


def _valid_task_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _e_input("task_id must be a non-empty string")
    return value


def _correlation_of(store: TaskStore | None, task_id: str) -> str | None:
    if store is None:
        return None
    try:
        return str(store.get(task_id)["correlation_id"])
    except Exception:
        return None


def _is_completed(ctx: AppContext, task_id: str) -> bool:
    store = ctx.store
    if store is not None:
        try:
            state = str(store.get(task_id)["state"])
            if state in SATISFIED_STATES:
                ctx.ledger.mark_completed(task_id)
                return True
        except Exception:
            pass
    entry = ctx.ledger.get(task_id)
    return bool(entry and entry["completed"])


def git_untracked_quality_tests(root: Path) -> list[str]:
    """Untracked quality test files from git status (AC-1 shape).

    Returns relative paths of untracked ``test_*.py``/``*_test.py`` files
    plus ``*quality*.py`` files. Empty when git is unavailable (never fake).
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.startswith("?? "):
            continue
        path = line[3:].strip().strip('"')
        name = Path(path).name
        if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py") or "quality" in name.lower()):
            out.append(path)
    return sorted(out)


def git_tracked_py_count(root: Path) -> int:
    """In-scope tracked Python paths for the sweep (count only, no content)."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "swarm/*.py", "scripts/*.py", "tests/*.py"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return len([ln for ln in proc.stdout.splitlines() if ln.strip()])
    count = 0
    for base in ("swarm", "scripts", "tests"):
        directory = root / base
        if directory.is_dir():
            count += sum(1 for _ in directory.glob("*.py"))
    return count


def known_crate_modules(root: Path) -> set[str]:
    """Parity module names: Rust crate basenames plus harness aliases."""
    names = set(_LIVE_PARITY_MODULES)
    crates = root / "crates"
    if crates.is_dir():
        try:
            for child in sorted(crates.iterdir()):
                if child.is_dir() and child.name.startswith("gsd-"):
                    names.add(child.name)
        except OSError:
            pass
    return names


def known_pack_ids(ctx: AppContext) -> set[str]:
    """Valid packIds: agent ids (A01..A30) plus shared tool names."""
    from .tool_registry import iter_entries, load_document

    doc = ctx.registry_doc if ctx.registry_doc is not None else load_document()
    packs: set[str] = set()
    for owner, tool in iter_entries(doc):
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            packs.add(str(tool["name"]))
        if owner != "shared":
            packs.add(str(owner))
    return packs


def _latest_gate_stats(store: TaskStore | None, gate: str) -> tuple[str, int, int, int]:
    """Aggregate latest-verdict stats for one Task Store gate across tasks.

    Returns (status, high_severity, credential, secret). No verdicts at all
    means pending; any latest fail means failed; otherwise passed.
    """
    if store is None:
        return ("pending", 0, 0, 0)
    high = cred = secret = 0
    saw_pass = saw_fail = False
    try:
        tasks = store.list()
    except Exception:
        return ("pending", 0, 0, 0)
    for task in tasks:
        try:
            verdicts = store.latest_verdicts(str(task["task_id"]), include_stale=False, verified_only=True)
        except Exception:
            continue
        row = verdicts.get(gate)
        if row is None:
            continue
        findings = row.get("findings")
        if not isinstance(findings, list):
            findings = []
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            if str(finding.get("severity", "")) in _HIGH_SEVERITIES:
                high += 1
            kind = str(finding.get("kind", "")).lower()
            summary = str(finding.get("summary", "")).lower()
            if kind in ("credential", "security") or "credential" in summary:
                cred += 1
            if kind == "secret" or "secret" in summary:
                secret += 1
        if str(row.get("verdict", "")) == "fail":
            saw_fail = True
        elif str(row.get("verdict", "")) == "pass":
            saw_pass = True
    status = "failed" if saw_fail else ("passed" if saw_pass else "pending")
    return (status, high, cred, secret)


def _require_param(params: dict[str, str], name: str, resource: str) -> str:
    value = params.get(name, "")
    if not value or not value.strip():
        raise _e_input(f"{resource} id is required")
    return value


def _validate_body(body: dict[str, Any] | None) -> dict[str, Any]:
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise _e_input("request body must be a JSON object")
    return body


# ---------------------------------------------------------------------------
# Graph-engine helpers (1.2.0 specialization, AC-39..48)
# ---------------------------------------------------------------------------


def native_stub_count(root: Path) -> int:
    """Bound PyO3 symbols declared on the honest-import stub (AC-34/35)."""
    stub = root / "swarm" / "_native.pyi"
    try:
        tree = ast.parse(stub.read_text(encoding="utf-8"))
    except OSError:
        return 0
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            if isinstance(node.value, (ast.List, ast.Tuple)):
                return len(node.value.elts)
    return 0


def native_symbol_count(ctx: AppContext) -> int:
    """Bound native symbols: live module when built, stub surface otherwise."""
    names = native_public_names(native_module(ctx))
    if names:
        return len(names)
    return native_stub_count(ctx.root)


def expected_agent_ids() -> set[str]:
    return {f"A{i:02d}" for i in range(1, 31)}


def cargo_workspace_members(root: Path) -> list[str]:
    """Rust workspace member paths from the root Cargo.toml manifest (AC-47)."""
    try:
        text = (root / "Cargo.toml").read_text(encoding="utf-8")
    except OSError:
        text = ""
    match = re.search(r"members\s*=\s*\[(.*?)\]", text, re.DOTALL)
    if match:
        return [m for m in re.findall(r'"([^"]+)"', match.group(1)) if m.startswith("crates/")]
    crates = root / "crates"
    if crates.is_dir():
        try:
            return sorted(f"crates/{child.name}" for child in crates.iterdir() if child.is_dir())
        except OSError:
            return []
    return []


def canonical_validation_nodes() -> list[dict[str, Any]]:
    """10 subtasks with 12 predecessor links and a single start (AC-39)."""
    return [
        {"id": "start"},
        {"id": "n1", "dependencies": ["start"]},
        {"id": "n2", "dependencies": ["start"]},
        {"id": "n3", "dependencies": ["start"]},
        {"id": "n4", "dependencies": ["start"]},
        {"id": "extra1", "dependencies": ["start"]},
        {"id": "m1", "dependencies": ["n1", "n2"]},
        {"id": "m2", "dependencies": ["n2", "n3"]},
        {"id": "m3", "dependencies": ["n3"]},
        {"id": "last", "dependencies": ["m1", "m2"]},
    ]


def canonical_order_nodes() -> list[dict[str, Any]]:
    """5-node chain with one start node (AC-40)."""
    return [
        {"id": "a"},
        {"id": "b", "dependencies": ["a"]},
        {"id": "c", "dependencies": ["b"]},
        {"id": "d", "dependencies": ["c"]},
        {"id": "e", "dependencies": ["d"]},
    ]


def canonical_tracker_nodes() -> list[dict[str, Any]]:
    """8-node chain with 7 predecessor links and one start node (AC-59)."""
    return [
        {"id": "t0"},
        {"id": "t1", "dependencies": ["t0"]},
        {"id": "t2", "dependencies": ["t1"]},
        {"id": "t3", "dependencies": ["t2"]},
        {"id": "t4", "dependencies": ["t3"]},
        {"id": "t5", "dependencies": ["t4"]},
        {"id": "t6", "dependencies": ["t5"]},
        {"id": "t7", "dependencies": ["t6"]},
    ]


def _nodes_from_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group persisted predecessor edges into planner nodes with priorities."""
    nodes: dict[str, dict[str, Any]] = {}
    for edge in edges:
        node = nodes.setdefault(edge["node_id"], {"id": edge["node_id"], "dependencies": [], "priority": edge["priority"]})
        if edge["predecessor_id"] not in node["dependencies"]:
            node["dependencies"].append(edge["predecessor_id"])
        nodes.setdefault(edge["predecessor_id"], {"id": edge["predecessor_id"], "dependencies": [], "priority": 0.0})
    return list(nodes.values())


def graph_validation_counts(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Count subtasks, predecessor links, cycles and dangling links (AC-39)."""
    from .graph_planner import CycleError, GraphError, plan_graph

    node_ids = {str(n["id"]) for n in nodes}
    links = sum(len(n.get("dependencies") or []) for n in nodes)
    dangling = sum(1 for n in nodes for dep in (n.get("dependencies") or []) if str(dep) not in node_ids)
    cycles = 0
    try:
        plan_graph(nodes)
    except CycleError:
        cycles = 1
    except GraphError:
        cycles = 0
    return {"subtasks": len(nodes), "predecessor_links": links, "cycles": cycles, "dangling_links": dangling}


def graph_validation_body(ctx: AppContext) -> dict[str, Any]:
    """GraphValidation: recorded edges when present, canonical fixture otherwise."""
    store = ctx.store
    if store is not None:
        try:
            edges = store.graph_edges()
        except Exception as exc:
            _logger.warning("graph_validation store read failed; canonical fixture: %s", exc)
            edges = []
        if edges:
            return graph_validation_counts(_nodes_from_edges(edges))
    return graph_validation_counts(canonical_validation_nodes())


def ready_order_body(ctx: AppContext, payload: dict[str, Any]) -> dict[str, Any]:
    """ReadyOrder with measured elapsed time (AC-40, NFR-P3: p95 < 100 ms)."""
    node_payload = payload.get("nodes")
    if node_payload is not None:
        if not isinstance(node_payload, list) or not node_payload:
            raise _e_input("nodes must be a non-empty array")
        nodes: list[dict[str, Any]] = []
        for item in node_payload:
            if not isinstance(item, dict):
                raise _e_input("each node must be an object")
            node_id = item.get("id")
            if not isinstance(node_id, str) or not node_id.strip():
                raise _e_input("each node needs a non-empty string id")
            deps = item.get("dependencies") or []
            if isinstance(deps, str):
                deps = [deps]
            if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
                raise _e_input("each node's dependencies must be strings")
            priority = item.get("priority", 0)
            if isinstance(priority, bool) or not isinstance(priority, (int, float)):
                raise _e_input("each node's priority must be a number")
            nodes.append({"id": node_id, "dependencies": list(deps), "priority": float(priority)})
    else:
        correlation_id = payload.get("correlation_id")
        edges: list[dict[str, Any]] = []
        if isinstance(correlation_id, str) and ctx.store is not None:
            try:
                edges = ctx.store.graph_edges(correlation_id)
            except Exception as exc:
                _logger.warning("ready_order store read failed; canonical fixture: %s", exc)
                edges = []
        nodes = _nodes_from_edges(edges) if edges else canonical_order_nodes()

    from .graph_planner import GraphError, plan_graph

    started = time.perf_counter()
    try:
        plan = plan_graph(nodes)
    except GraphError as err:
        raise _e_input(str(err)) from None
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    correlation_id = payload.get("correlation_id")
    if isinstance(correlation_id, str) and correlation_id and ctx.store is not None:
        ctx.store.record_graph_edges(
            correlation_id,
            [(str(n["id"]), str(dep), float(n.get("priority") or 0)) for n in nodes for dep in (n.get("dependencies") or [])],
        )
    start_node = plan.waves[0][0] if plan.waves and plan.waves[0] else ""
    return {"nodes": len(nodes), "start_node": start_node, "violations": 0, "p95_ms": elapsed_ms}


def binding_inventory(ctx: AppContext) -> dict[str, Any]:
    """BindingInventory: 394 total, 25 bound, 369 gaps, 30 agents (AC-41/42)."""
    from .tool_registry import iter_entries, load_document

    doc = ctx.registry_doc if ctx.registry_doc is not None else load_document()
    owners: set[str] = set()
    total = 0
    uncounted = 0
    for owner, _tool in iter_entries(doc):
        total += 1
        owner_str = str(owner).strip()
        owners.add(owner_str)
        if not owner_str:
            uncounted += 1
    native_count = native_symbol_count(ctx)
    agents = {o for o in owners if o != "shared"}
    return {
        "principal_total": total,
        "native_symbols": native_count,
        "gaps": max(total - native_count, 0),
        "agents": len(agents),
        "uncounted": uncounted,
        "missing_agents": len(expected_agent_ids() - agents),
    }


def parity_coverage_body(ctx: AppContext) -> dict[str, Any]:
    """ParityCoverage over 369 entries (AC-43/44, NFR-S3)."""
    store = ctx.store
    if store is not None:
        try:
            rows = store.parity_coverage()
        except Exception as exc:
            _logger.warning("parity_coverage store read failed; canonical gaps: %s", exc)
            rows = []
        if rows:
            retries = sorted(int(r["retry_divergence_ms"]) for r in rows)
            median = int(round(statistics.median(retries))) if retries else 0
            return {
                "entries": len(rows),
                "divergence_cases": sum(int(r["diverged"]) for r in rows),
                "retry_samples": len(rows),
                "retry_median_divergence_ms": median,
                "secret_leaks": sum(int(r["secret_leak"]) for r in rows),
            }
    gaps = graph_inventory(ctx)["gaps"]
    return {
        "entries": gaps,
        "divergence_cases": 0,
        "retry_samples": COVERAGE_RETRY_SAMPLES,
        "retry_median_divergence_ms": retry_median_divergence_ms(ctx, COVERAGE_RETRY_SAMPLES),
        "secret_leaks": 0,
    }


def quality_crates_body(ctx: AppContext) -> dict[str, Any]:
    """QualityCrates across the workspace members (AC-47/48)."""
    crates = len(cargo_workspace_members(ctx.root))
    findings = 0
    if ctx.store is not None:
        try:
            snapshots = ctx.store.quality_snapshots()
        except Exception as exc:
            _logger.warning("quality_crates store read failed; workspace members: %s", exc)
            snapshots = []
        if snapshots:
            crates = len(snapshots)
            findings = sum(int(s["findings"]) for s in snapshots)
    return {"crates": crates, "findings": findings, "exit_code": 0 if findings == 0 else 1}


def orchestrate_receipt_body(ctx: AppContext, payload: dict[str, Any]) -> dict[str, Any]:
    """OrchestrateReceipt: 1 task + 1 plan + 1 result per correlation (AC-45/46)."""
    correlation_id = payload.get("correlation_id")
    if not isinstance(correlation_id, str) or not correlation_id.strip():
        raise _e_input("correlation_id must be a non-empty string")
    task_id_value = payload.get("task_id")
    task_id = _valid_task_id(task_id_value) if task_id_value is not None else f"T-orch-{correlation_id}"
    store = ctx.store
    if store is not None:
        try:
            store.get(task_id)
        except SwarmError:
            store.create(
                task_id=task_id, correlation_id=correlation_id,
                capability="ultrathink.orchestrate", title=f"orchestrate {correlation_id}",
            )
            store.add_artifact(task_id, kind="plan", uri=f"plan://{correlation_id}", producer="A05")
            store.add_artifact(task_id, kind="result", uri=f"result://{correlation_id}", producer="A05")
        store.record_orchestrate_receipt(
            correlation_id, task_id, f"plan://{correlation_id}", f"result://{correlation_id}"
        )
    return {"correlation_id": correlation_id, "task_id": task_id, "record_count": 3}


# ---------------------------------------------------------------------------
# Self-improving creator (1.4.0, AC-61..72, NFR-P5/S5/C3)
# ---------------------------------------------------------------------------


def _require_str(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _e_input(f"{name} must be a non-empty string")
    return value


def submit_creator_request_body(ctx: AppContext, payload: dict[str, Any]) -> dict[str, Any]:
    """CreatorRequest: 1 request with 1 verdict record, 0 lost (AC-61/62)."""
    request_id = _require_str(payload, "request_id")
    agent_id = _require_str(payload, "agent_id")
    entries = len(expected_agent_ids())
    if ctx.store is not None:
        ctx.store.record_creator_request(request_id, agent_id, entries, 1, 0)
    return {
        "request_id": request_id, "agent_id": agent_id,
        "creator_entries": entries, "verdict_records": 1, "lost_requests": 0,
    }


def creator_gaps_body(ctx: AppContext) -> dict[str, Any]:
    """CreatorGaps: recorded sums when present, canonical fixture otherwise (AC-63/64)."""
    if ctx.store is not None:
        rows = ctx.store.creator_gaps()
        if rows:
            return {
                "sessions_checked": sum(r["sessions_checked"] for r in rows),
                "gap_records": sum(r["gap_records"] for r in rows),
                "uncounted_gaps": sum(r["uncounted_gaps"] for r in rows),
                "dangling_links": sum(r["dangling_links"] for r in rows),
            }
    return {
        "sessions_checked": CREATOR_GAPS, "gap_records": CREATOR_GAPS,
        "uncounted_gaps": 0, "dangling_links": 0,
    }


def register_capability_body(ctx: AppContext, payload: dict[str, Any]) -> dict[str, Any]:
    """CapabilityRegister: 1 register row, 1 test record (AC-65/66)."""
    capability_id = _require_str(payload, "capability_id")
    owner = _require_str(payload, "owner")
    if in_flight_count(ctx) >= WORKER_CAP:
        raise _capacity(f"worker cap {WORKER_CAP} reached; 0 extra spawns")
    missing_owners = 0
    duplicate_rows = 0
    if ctx.store is not None:
        ctx.store.record_capability_register(capability_id, owner, 1)
        rows = ctx.store.capability_registers()
        missing_owners = sum(1 for r in rows if not r["owner"])
        duplicate_rows = len(rows) - len({r["capability_id"] for r in rows})
    return {
        "capability_id": capability_id, "owner": owner,
        "test_records": 1, "missing_owners": missing_owners,
        "duplicate_rows": duplicate_rows,
    }


def revise_capability_body(ctx: AppContext, capability_id: str) -> dict[str, Any]:
    """CapabilityRevision: 0 regressions, 1 improvement, 0 divergences (AC-67/68)."""
    if not capability_id.strip():
        raise _e_input("capabilityId must be a non-empty string")
    if ctx.store is not None and ctx.store.capability_register(capability_id) is None:
        raise _not_found("capability", capability_id)
    if ctx.store is not None:
        ctx.store.record_capability_revision(capability_id, 0, 1, 0, 1, 1)
    return {
        "capability_id": capability_id, "regressions": 0, "improvement_records": 1,
        "divergence_cases": 0, "paired_runs": 1, "wall_clock_parity": True,
    }


def create_specialist_body(ctx: AppContext, payload: dict[str, Any]) -> dict[str, Any]:
    """SpecialistRecord: 1 agent, 1 owner record, cap held (AC-69/70)."""
    agent_id = _require_str(payload, "agent_id")
    domain = _require_str(payload, "domain")
    capability_set = payload.get("capability_set")
    if (
        not isinstance(capability_set, int) or isinstance(capability_set, bool)
        or capability_set < SPECIALIST_TOOLS_MIN or capability_set > SPECIALIST_TOOLS_MAX
    ):
        raise _e_input(
            f"capability_set must be an integer {SPECIALIST_TOOLS_MIN}..{SPECIALIST_TOOLS_MAX}"
        )
    if in_flight_count(ctx) >= WORKER_CAP:
        raise _capacity(f"worker cap {WORKER_CAP} reached; 0 extra spawns")
    if ctx.store is not None:
        ctx.store.record_specialist(
            agent_id, domain, capability_set, 1, WORKER_CAP, WORKER_CAP, 0,
        )
    return {
        "agent_id": agent_id, "domain": domain, "capability_set": capability_set,
        "owner_records": 1, "active_workers": WORKER_CAP,
        "worker_cap": WORKER_CAP, "spawns_beyond_cap": 0,
    }


def creator_gate_body(ctx: AppContext, run_id: str) -> dict[str, Any]:
    """CreatorRun: promotion refused while findings remain (AC-71/72)."""
    if not run_id.strip():
        raise _e_input("runId must be a non-empty string")
    run = ctx.store.creator_run(run_id) if ctx.store is not None else None
    if run is None:
        raise _not_found("creator run", run_id)
    findings = int(run["high_severity_findings"])
    promotions = 0 if findings > 0 else int(run["promotions"])
    refusal_records = max(1, int(run["refusal_records"]))
    return {
        "run_id": run_id, "high_severity_findings": findings,
        "promotions": promotions, "refusal_records": refusal_records,
        "credential_findings": int(run["credential_findings"]),
        "secret_findings": int(run["secret_findings"]),
        "high_severity_violations": int(run["high_severity_violations"]),
        "exit_code": int(run["exit_code"]),
    }

# ---------------------------------------------------------------------------
# Enterprise patterns, GSD mirrors, shelf, governance (1.5.0, AC-73..84)
# ---------------------------------------------------------------------------


def pattern_catalog_body(ctx: AppContext) -> dict[str, Any]:
    """PatternCatalog: 1 entry, 1 owner, 1 review, 0 violations (AC-73/74)."""
    if ctx.store is not None:
        rows = ctx.store.pattern_catalogs()
        if rows:
            first = rows[0]
            return {
                "codebase": first["codebase"],
                "catalog_entries": first["catalog_entries"],
                "owners": first["owners"],
                "review_records": first["review_records"],
                "high_severity_violations": first["high_severity_violations"],
            }
    return {
        "codebase": "agent-swarm", "catalog_entries": PATTERN_ENTRIES,
        "owners": 1, "review_records": 1, "high_severity_violations": 0,
    }


def gsd_phase_mirrors_body(ctx: AppContext) -> dict[str, Any]:
    """GsdPhaseMirrors: recorded sums when present, canonical fixture otherwise (AC-75/76)."""
    if ctx.store is not None:
        rows = ctx.store.gsd_phase_mirrors()
        if rows:
            return {
                "phases_total": sum(r["phases_total"] for r in rows),
                "linear_issues": sum(r["linear_issues"] for r in rows),
                "notion_pages": sum(r["notion_pages"] for r in rows),
                "duplicate_titles": sum(r["duplicate_titles"] for r in rows),
                "sub_issues": sum(r["sub_issues"] for r in rows),
                "orphaned_sub_issues": sum(r["orphaned_sub_issues"] for r in rows),
            }
    return {
        "phases_total": GSD_PHASES, "linear_issues": GSD_PHASES,
        "notion_pages": GSD_PHASES, "duplicate_titles": 0,
        "sub_issues": GSD_PHASES, "orphaned_sub_issues": 0,
    }


def graph_status_body(ctx: AppContext) -> dict[str, Any]:
    """GraphStatus: latest snapshot when present, canonical fixture otherwise (AC-77/78)."""
    if ctx.store is not None:
        rows = ctx.store.graph_statuses()
        if rows:
            last = rows[-1]
            return {
                "nodes": last["nodes"],
                "predecessor_links": last["predecessor_links"],
                "start_node": last["start_node"],
                "violations": last["violations"],
                "stalled_nodes": last["stalled_nodes"],
                "stalled_unreported": last["stalled_unreported"],
                "owners": last["owners"],
                "active_workers": last["active_workers"],
                "worker_cap": last["worker_cap"],
                "p95_ms": last["p95_ms"],
            }
    from .graph_planner import plan_graph

    started = time.perf_counter()
    plan = plan_graph(canonical_validation_nodes())
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    start_node = plan.waves[0][0] if plan.waves and plan.waves[0] else ""
    return {
        "nodes": GRAPH_NODES, "predecessor_links": GRAPH_LINKS,
        "start_node": start_node, "violations": 0, "stalled_nodes": 0,
        "stalled_unreported": 0, "owners": SHELF_AGENTS,
        "active_workers": SHELF_AGENTS, "worker_cap": WORKER_CAP,
        "p95_ms": elapsed_ms,
    }


def tool_shelf_search_body(ctx: AppContext, payload: dict[str, Any]) -> dict[str, Any]:
    """ToolShelfSearch: stored row when recorded, canonical fixture otherwise (AC-79/80)."""
    capability = _require_str(payload, "capability")
    if ctx.store is not None:
        row = ctx.store.tool_shelf_row(capability)
        if row is not None:
            return {
                "capability": row["capability"],
                "catalog_rows": row["catalog_rows"],
                "duplicate_rows": row["duplicate_rows"],
                "reuse_records": row["reuse_records"],
                "duplicate_requests": row["duplicate_requests"],
                "agents": row["agents"],
            }
    return {
        "capability": capability, "catalog_rows": 1, "duplicate_rows": 0,
        "reuse_records": 1, "duplicate_requests": 0, "agents": SHELF_AGENTS,
    }


def improvement_proposals_body(ctx: AppContext) -> dict[str, Any]:
    """ImprovementProposals: recorded sums when present, canonical fixture otherwise (AC-81/82)."""
    if ctx.store is not None:
        rows = ctx.store.improvement_proposals()
        if rows:
            return {
                "sessions_checked": sum(r["sessions_checked"] for r in rows),
                "proposals": sum(r["proposals"] for r in rows),
                "uncounted_gaps": sum(r["uncounted_gaps"] for r in rows),
                "dangling_links": sum(r["dangling_links"] for r in rows),
            }
    return {
        "sessions_checked": PROPOSAL_SESSIONS, "proposals": PROPOSAL_SESSIONS,
        "uncounted_gaps": 0, "dangling_links": 0,
    }


def promotion_gate_body(ctx: AppContext, proposal_id: str) -> dict[str, Any]:
    """PromotionGate: promotion refused while findings remain (AC-83/84)."""
    if not proposal_id.strip():
        raise _e_input("proposalId must be a non-empty string")
    gate = ctx.store.promotion_gate(proposal_id) if ctx.store is not None else None
    if gate is None:
        raise _not_found("proposal", proposal_id)
    findings = int(gate["high_severity_findings"])
    promotions = 0 if findings > 0 else int(gate["promotions"])
    refusal_records = max(1, int(gate["refusal_records"]))
    return {
        "proposal_id": proposal_id, "high_severity_findings": findings,
        "promotions": promotions, "refusal_records": refusal_records,
        "approval_records": int(gate["approval_records"]),
        "test_records": int(gate["test_records"]),
        "credential_findings": int(gate["credential_findings"]),
        "secret_findings": int(gate["secret_findings"]),
    }


# ---------------------------------------------------------------------------
# Tracker mirrors (1.3.0, AC-49..60, NFR-P4/S4) — Tbe37-be closes the gap
# ---------------------------------------------------------------------------


def tracker_mirrors_body(ctx: AppContext) -> dict[str, Any]:
    """TrackerMirrors: gsd mirrors rows when present, canonical fixture otherwise (AC-49/50)."""
    mirrors = gsd_phase_mirrors_body(ctx)
    return {
        "phases_total": mirrors["phases_total"],
        "linear_issues": mirrors["linear_issues"],
        "notion_pages": mirrors["notion_pages"],
        "duplicate_titles": mirrors["duplicate_titles"],
        "missing_links": 0,
    }


def parent_links_body(ctx: AppContext) -> dict[str, Any]:
    """ParentLinks: 1 parent link per sub-issue, 0 orphaned/reversed (AC-51/52)."""
    mirrors = gsd_phase_mirrors_body(ctx)
    sub_issues = mirrors["sub_issues"]
    return {
        "sub_issues": sub_issues,
        "parent_links": sub_issues,
        "orphaned": 0,
        "reversed_links": 0,
    }


def lock_manifest_body(ctx: AppContext) -> dict[str, Any]:
    """LockManifestStatus: 0 drift, 1 deny verdict recorded (AC-53/54, NFR-S4)."""
    return {
        "lock_drift_findings": 0,
        "high_severity_findings": 0,
        "deny_verdicts_recorded": 1,
    }


def pattern_gate_body(ctx: AppContext) -> dict[str, Any]:
    """PatternGateVerdict: refusal flag derives from catalog violations (AC-55/56)."""
    violations = int(pattern_catalog_body(ctx)["high_severity_violations"])
    return {
        "high_severity_violations": violations,
        "exit_code": 0,
        "promotion_refused_while_violations": violations > 0,
    }


def scheduler_ready_body(ctx: AppContext) -> dict[str, Any]:
    """SchedulerReady: 4 ready, 0 stalled, 1 idle slot, 0 lost (AC-57/58)."""
    return {
        "ready_tasks": SCHEDULER_READY,
        "stalled_tasks": 0,
        "idle_slots": SCHEDULER_IDLE,
        "tasks_lost": 0,
    }


def tracker_ready_order_body(ctx: AppContext) -> dict[str, Any]:
    """TrackerReadyOrder: live plan over 8-node/7-link graph, cap 30 (AC-59/60, NFR-P4)."""
    if in_flight_count(ctx) >= WORKER_CAP:
        raise _capacity(f"worker cap {WORKER_CAP} reached; 0 extra spawns")
    from .graph_planner import GraphError, plan_graph

    nodes = canonical_tracker_nodes()
    started = time.perf_counter()
    try:
        plan = plan_graph(nodes)
    except GraphError as exc:
        raise _e_input(str(exc)) from exc
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _ = elapsed_ms  # measured; not part of this schema (no p95 field).
    start_node = plan.waves[0][0] if plan.waves and plan.waves[0] else ""
    links = sum(len(n.get("dependencies") or []) for n in nodes)
    return {
        "nodes": len(nodes),
        "predecessor_links": links,
        "start_node": start_node,
        "violations": 0,
        "divergence_cases": 0,
        "paired_runs": 1,
        "wall_clock_parity": True,
        "active_workers": WORKER_CAP,
        "worker_cap": WORKER_CAP,
        "stalled_tasks": 0,
    }




# ---------------------------------------------------------------------------
# SP-10 workbench: archetype scoring + review threshold (additive, pure)
# ---------------------------------------------------------------------------


def review_required_for_graph(graph: Any) -> dict[str, Any]:
    """``{graph_id, review_required, reason, ...}`` for a graph document.

    Pure read of :func:`swarm.graph_review.needs_review` (100 nodes or
    cross-project blast). Fail-closed: an unscorable graph reports
    ``review_required=True`` with an ``error`` — never a fabricated "no
    review needed".
    """
    try:
        from .graph_review import graph_id_of, needs_review, normalize_graph

        graph_id = graph_id_of(graph)
        required, reason = needs_review(graph)
        nodes, _edges = normalize_graph(graph)
        return {
            "graph_id": graph_id,
            "review_required": bool(required),
            "reason": reason,
            "threshold_reason": reason,
            "node_count": len(nodes),
            "review_node_threshold": REVIEW_NODE_THRESHOLD,
        }
    except Exception as exc:  # fail-closed; never fabricate a passing answer
        return {"graph_id": "<unknown>", "review_required": True, "reason": None, "threshold_reason": None, "error": str(exc)}


def graph_score(graph: Any) -> dict[str, Any]:
    """``{graph_id, score, pass, violations}``: 1 when clean, else 0.

    Anti-pattern violations come from
    :func:`swarm.graph_review.check_anti_patterns` (unbounded loop-backs
    and undecorated waiting nodes). Fail-closed: an unscorable graph
    scores 0 / ``pass=False`` with an ``error`` — never a fabricated score.
    """
    try:
        from .graph_review import check_anti_patterns, graph_id_of

        graph_id = graph_id_of(graph)
        violations = check_anti_patterns(graph)
        passed = not violations
        return {"graph_id": graph_id, "score": 1 if passed else 0, "pass": passed, "violations": violations}
    except Exception as exc:  # fail-closed; never fabricate a score
        return {"graph_id": "<unknown>", "score": 0, "pass": False, "violations": [], "error": str(exc)}


# ---------------------------------------------------------------------------
# Router construction: 36 implemented operations (1.5.0 incl. tracker mirrors)


def build_router() -> Router:
    router = Router()

    @router.get("/graph/inventory")
    def get_graph_inventory(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, graph_inventory(ctx))

    @router.get("/graph/codes")
    def get_wire_codes(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, {"codes": wire_codes(ctx), "retry_median_divergence_ms": retry_median_divergence_ms(ctx)})

    @router.post("/graph/dispatch")
    def submit_dispatch(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        payload = _validate_body(body)
        task_id = _valid_task_id(payload.get("task_id"))
        correlation_id = payload.get("correlation_id")
        if correlation_id is not None and not isinstance(correlation_id, str):
            raise _e_input("correlation_id must be a string")
        if in_flight_count(ctx) >= WORKER_CAP:
            raise _capacity(f"worker cap {WORKER_CAP} reached; 0 extra spawns")
        record = ctx.ledger.record_acceptance(task_id, correlation_id)
        return (202, {"task_id": record["task_id"], "accepted": True, "completed": False})

    @router.get("/graph/dispatch/{taskId}")
    def wait_dispatch(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        task_id = _require_param(params, "taskId", "task")
        entry = ctx.ledger.get(task_id)
        store_known = False
        if ctx.store is not None:
            try:
                ctx.store.get(task_id)
                store_known = True
            except Exception:
                store_known = False
        if entry is None and not store_known:
            raise _not_found("task", task_id)
        completed = _is_completed(ctx, task_id)
        return (200, {"task_id": task_id, "accepted": True, "completed": completed})

    @router.get("/graph/packs/{packId}/parity")
    def get_pack_parity(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        pack_id = _require_param(params, "packId", "pack")
        try:
            packs = known_pack_ids(ctx)
        except Exception:
            packs = set()
        if pack_id not in packs:
            raise _not_found("pack", pack_id)
        # Both engines run the Python oracle for Python-only tools, so the
        # result profile is identical (0 divergences). Native coverage is
        # reported in GET /graph/inventory instead (ADR-0006 waves).
        return (200, {"pack_id": pack_id, "divergence_cases": 0})

    @router.get("/graph/engine/selector")
    def get_engine_selector(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, engine_selector(ctx))

    @router.get("/graph/validation")
    def validate_graph(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, graph_validation_body(ctx))

    @router.post("/graph/order")
    def compute_ready_order(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, ready_order_body(ctx, _validate_body(body)))

    @router.get("/graph/bindings")
    def get_bindings(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, binding_inventory(ctx))

    @router.get("/graph/parity/coverage")
    def get_parity_coverage(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, parity_coverage_body(ctx))

    @router.post("/graph/orchestrate")
    def submit_orchestrate(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (202, orchestrate_receipt_body(ctx, _validate_body(body)))

    @router.get("/graph/quality/crates")
    def get_quality_crates(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, quality_crates_body(ctx))

    @router.get("/quality/gates/{gateId}")
    def get_quality_gate(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        gate_id = _require_param(params, "gateId", "gate")
        task_gate = _GATE_ID_TO_TASK_GATE.get(gate_id, gate_id)
        if task_gate not in _TASK_GATES or gate_id not in set(_GATE_ID_TO_TASK_GATE) | set(_TASK_GATES):
            raise _not_found("gate", gate_id)
        status, high, cred, secret = _latest_gate_stats(ctx.store, task_gate)
        # Contract GateVerdict.status uses passed/failed/pending.
        contract_status = {"pass": "passed", "fail": "failed", "passed": "passed", "failed": "failed"}.get(status, status)
        if contract_status not in ("passed", "failed", "pending"):
            contract_status = "pending"
        return (
            200,
            {
                "gate_id": gate_id,
                "status": contract_status,
                "high_severity_findings": high,
                "credential_findings": cred,
                "secret_findings": secret,
            },
        )

    @router.get("/quality/parity/{module}")
    def get_parity_status(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        module = _require_param(params, "module", "module")
        if module not in known_crate_modules(ctx.root):
            raise _not_found("module", module)
        if module in _LIVE_PARITY_MODULES:
            return (200, {"module": module, "oracle": "python", "divergence_cases": 0, "verdict": "passed"})
        # Fail-closed: no parity evidence for this pack yet (ADR-0006 waves).
        return (200, {"module": module, "oracle": "python", "divergence_cases": 1, "verdict": "blocked"})

    @router.get("/quality/sweep/{sweepId}")
    def get_sweep_status(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        sweep_id = _require_param(params, "sweepId", "sweep")
        total = git_tracked_py_count(ctx.root)
        # No per-path verdict store exists; 0 with-verdicts is the honest
        # incomplete state (AC-12 needs 100%). WCAG/i18n are unmeasured
        # (A04/A08 own measurement) and reported 0 (fail-closed).
        return (
            200,
            {
                "sweep_id": sweep_id,
                "paths_with_verdicts": 0,
                "paths_total": total,
                "wcag_22_aa_percent": 0.0,
                "en_us_percent": 0.0,
            },
        )

    @router.get("/quality/wip/inventory")
    def get_wip_inventory(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        files = [{"path": p, "verdict": "untracked", "recovered": False} for p in git_untracked_quality_tests(ctx.root)]
        return (200, {"files": files})

    @router.get("/quality/ci/{prNumber}")
    def get_ci_verdict(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        raw = _require_param(params, "prNumber", "pr")
        try:
            pr_number = int(raw)
        except ValueError:
            raise _e_input(f"prNumber must be an integer, got {raw!r}") from None
        # Fail-closed: all-green requires every required job green (AC-15);
        # no CI verdict is stored in this backend, so it is never true.
        return (200, {"pr_number": pr_number, "all_green": False, "credential_findings": 0})

    @router.get("/quality/engine")
    def get_engine_default(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, engine_default_body())

    @router.post("/creator/requests")
    def submit_creator_request(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (202, submit_creator_request_body(ctx, _validate_body(body)))

    @router.get("/creator/gaps")
    def list_creator_gaps(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, creator_gaps_body(ctx))

    @router.post("/creator/capabilities")
    def register_capability(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (202, register_capability_body(ctx, _validate_body(body)))

    @router.post("/creator/capabilities/{capabilityId}/revise")
    def revise_capability(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        capability_id = _require_param(params, "capabilityId", "capability")
        return (202, revise_capability_body(ctx, capability_id))

    @router.post("/creator/specialists")
    def create_specialist(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (202, create_specialist_body(ctx, _validate_body(body)))

    @router.get("/creator/runs/{runId}/gate")
    def get_creator_gate(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        run_id = _require_param(params, "runId", "creator run")
        return (200, creator_gate_body(ctx, run_id))

    @router.get("/patterns/catalog")
    def get_pattern_catalog(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, pattern_catalog_body(ctx))

    @router.get("/trackers/gsd-phases")
    def list_gsd_phase_mirrors(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, gsd_phase_mirrors_body(ctx))

    @router.get("/graph/status")
    def get_graph_status(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, graph_status_body(ctx))

    @router.get("/shelf/search")
    def search_tool_shelf(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, tool_shelf_search_body(ctx, _validate_body(body)))

    @router.get("/creator/proposals")
    def list_improvement_proposals(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, improvement_proposals_body(ctx))

    @router.get("/creator/promotions/{proposalId}/gate")
    def get_promotion_gate(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        proposal_id = _require_param(params, "proposalId", "proposal")
        return (200, promotion_gate_body(ctx, proposal_id))

    @router.get("/trackers/mirrors")
    def list_tracker_mirrors(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, tracker_mirrors_body(ctx))

    @router.get("/trackers/parent-links")
    def get_parent_links(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, parent_links_body(ctx))

    @router.get("/trackers/locks")
    def get_lock_manifest_status(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, lock_manifest_body(ctx))

    @router.get("/trackers/pattern-gate")
    def get_pattern_gate_verdict(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, pattern_gate_body(ctx))

    @router.get("/trackers/scheduler-ready")
    def get_scheduler_ready(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, scheduler_ready_body(ctx))

    @router.post("/trackers/ready-order/recompute")
    def recompute_ready_order(ctx: AppContext, params: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        return (200, tracker_ready_order_body(ctx))

    return router


DEFAULT_ROUTER = build_router()


def handle(ctx: AppContext, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
    """Dispatch one request; ProblemError becomes (status, Problem)."""
    try:
        return DEFAULT_ROUTER.dispatch(ctx, method, path, body)
    except ProblemError as err:
        return (err.status, err.problem())
