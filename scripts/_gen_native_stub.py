#!/usr/bin/env python3
"""Regenerate ``swarm/_native.pyi`` from the authored stub template below.

The template blocks (signatures and docstrings, keyed by export name) are the
source of truth; the ``.pyi`` on disk is generated output — edit the blocks
here, never the stub. This mirrors ``scripts/_gen_loop_contract_registry.py``:
run with ``--check`` to fail (exit 1) when the stub on disk has drifted from
the template; CI runs the check via ``tests/test_native_handshake.py``.

The generator also reconciles the template's public names against the real
extension exports (``probe_runtime_names`` reads ``dir()`` on the built
``swarm._native``): a runtime-only name, or a template name the runtime does
not export, is unexplained drift — except ``native_api_version``, which a
stale local ``.so`` legitimately lacks until the Rust change is rebuilt, and
only while ``crates/gsd-python/src/lib.rs`` registers it. ``_ShutdownReport``
is a private ``TypedDict`` typing aid (``ChatPool.shutdown``'s return), not an
export: it is emitted before ``ChatPool`` and excluded from ``__all__``.
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
STUB_PATH = ROOT / "swarm" / "_native.pyi"
NATIVE_LIB_RS = ROOT / "crates" / "gsd-python" / "src" / "lib.rs"

_HEADER = '''"""Type stubs for the PyO3 extension ``swarm._native`` (crates/gsd-python/src/lib.rs).

GENERATED FILE — do not edit. Regenerate with ``python3 scripts/_gen_native_stub.py``
(the authored template blocks live in that script; ``--check`` fails on drift).

The stub declares exactly the names the extension exports: the error-code, retry, ``orch_status`` and redaction functions, and the
scheduler primitives and runtime of Phase 14.4 (``sched_*``, ``ClaimTable``, ``AimdLimiter``, ``run_scheduler``; logic in
crates/gsd-sched-core, wrappers in crates/gsd-python/src/{sched,sched_run}.rs) plus the additive graph family
(``graph_*``, ``GraphReport``, ``registry_lookup``, ``error_from_py``; wrappers in crates/gsd-python/src/pyo3/module.rs).
``tests/typecheck`` and stubtest against the installed wheel keep it in step. Every scheduler call that is given
an invalid value raises ``ValueError`` whose message starts with the wire code (``E-INPUT: <operation> failed: ...``);
a Rust panic is ``E-INTERNAL`` and never a ``PanicException``.

Module version handshake: ``native_api_version()`` returns ``"native/1"``;
``swarm._native_loader.load_native`` refuses any other value loudly
(``NativeVersionMismatchError`` naming expected and actual).
"""

from types import TracebackType
from typing import Self, TypedDict, final

'''

# (export name, stub block) in emission order. ``_ShutdownReport`` is private
# (excluded from __all__); every other name must be a real runtime export.
_BLOCKS: list[tuple[str, str]] = [
    ("wire_codes", '''def wire_codes() -> list[str]: ...'''),
    ("code_from_wire", '''def code_from_wire(code: str) -> str: ...'''),
    ("retry_policy", '''def retry_policy() -> dict[str, object]: ...'''),
    ("orch_status_invoke", '''def orch_status_invoke(request: bytes) -> bytes: ...'''),
    ("decode_reply_wire", '''def decode_reply_wire(reply: bytes) -> dict[str, object]: ...'''),
    ("redact_spans", '''def redact_spans(text: str) -> list[tuple[int, int]]: ...'''),
    ("sched_order_ready", '''def sched_order_ready(rows: list[tuple[str | None, int | None, float | None]]) -> list[int]:
    """Indices of ``rows`` (priority, dag_depth, created_at) in dispatch order: a stable permutation. A missing or unknown priority is ``P2``."""
    ...'''),
    ("sched_normalize_claim", '''def sched_normalize_claim(pattern: str) -> str:
    """The canonical form of a claim pattern; ``ValueError`` for an empty, absolute, ``~`` or ``..`` pattern."""
    ...'''),
    ("sched_claims_overlap", '''def sched_claims_overlap(a: str, b: str) -> bool:
    """Whether two claim patterns can match a common path, whatever their modes; ``ValueError`` for an invalid pattern."""
    ...'''),
    ("sched_backoff_s", '''def sched_backoff_s(attempt: int, base_s: float, cap_s: float, jitter: float, unit: float) -> float:
    """Delay before retry ``attempt``; ``unit`` is the caller's jitter sample in [-1, 1]. ``ValueError`` for a jitter outside [0, 1] or a base or cap <= 0."""
    ...'''),
    ("sched_drain_plan", '''def sched_drain_plan(
    cancel_grace_s: float, shutdown_budget_s: float, kill_grace_max_s: float, stop_grace_s: float, kill_settle_s: float
) -> tuple[float, float]:
    """The cancel drain schedule ``(grace_s, kill_grace_s)``; ``ValueError`` for a NaN argument."""
    ...'''),
    ("run_scheduler", '''def run_scheduler(
    ports: object, *, cleanup_fence: NativeCleanupFence, max_concurrent: int, barrier: bool, once: bool, budget: int, max_rounds: int,
    fail_streak: int, cooldown_s: float, retry_cap_s: float, backoff_base_s: float, backoff_cap_s: float,
    wait_tick_s: float, internal_failure_limit: int, cancel_grace_s: float, shutdown_budget_s: float,
    kill_grace_s: float, kill_settle_s: float,
) -> dict[str, object]:
    """Run the existing native loop/pool with sixteen required resolved options, sixteen host callbacks and one fresh
    ``NativeCleanupFence``.

    Returns exactly rounds, dispatched, effective_parallel, closed, extension_down, abandoned, stopped and waiting.
    Loop callback exceptions retain their original object/type/traceback; worker faults are isolated via internal_failure.
    New native summaries are fixed safe constants, not exception text. Native panic hook support requires cooperative
    quiescent host hook setup at first entry; later/concurrent host hook replacement is unsupported.
    A loop exception stops dispatch but does not join in-flight native workers. ``cleanup_fence`` must be fresh: a claimed
    fence raises ``ValueError``. Wait on it until the run's native references are released before finalizing the interpreter.
    This does not add a worker join, hard preemption, or a guarantee for interpreter exit with stuck callbacks.

    Host records. ``begin_pass`` rows carry ``created_at`` and ``retry_after`` as ``None`` or real numbers. NaN is ``E-INPUT``:
    ``created_at`` has no ordering meaning for NaN. For ``retry_after`` the oracle would not hold a task back on NaN (``until > now``
    is false), but the binding refuses NaN so that a host never sends one by accident. ``+inf`` holds a task out of every pass;
    in continuous mode the loop then waits until cancel. ``-inf`` is accepted, as the oracle orders it. ``observe_pass`` receives
    a dict with exactly the keys ``round``, ``ready``, ``submitted``, ``effective_parallel``, ``free``, ``in_flight``, ``skipped``
    and ``unsubmitted``, in that order. ``skipped`` lists ``(task_id, reason)`` pairs in first-skipped order. ``unsubmitted`` lists
    ``(task_id, agent_id)`` leases granted in selection order whose dispatch is not in flight after a stop or a port error; the
    host must settle each pair, and a dispatch already in flight is never listed.
    """
    ...'''),
    ("NativeCleanupFence", '''@final
class NativeCleanupFence:
    """Single-use per-run native cleanup observer. ``wait`` is False while native references remain and True once they are
    released; True is terminal and repeatable, and a claimed fence is never reused. Thread-safe."""

    def __new__(cls) -> Self: ...
    def wait(self, timeout_s: float) -> bool:
        """Wait at most ``timeout_s`` seconds (zero polls for 0), releasing the GIL. ``ValueError`` (``E-INPUT``) for a fresh
        fence or an invalid timeout."""
        ...'''),
    ("ClaimTable", '''@final
class ClaimTable:
    """Claims per owner; ``acquire`` is all-or-nothing and an owner never conflicts with itself. Thread-safe."""

    def __new__(cls) -> Self: ...
    def acquire(self, owner: str, claims: list[tuple[str, str]]) -> tuple[bool, list[tuple[str, str, str]]]:
        """Claims are ``(pattern, mode)``, mode ``"exclusive"`` or ``"shared"``. Returns ``(True, [])`` or ``(False, conflicts)``, each conflict
        ``(holder, held_pattern, requested_pattern)``. ``ValueError`` for an invalid pattern or mode, before anything changes."""
        ...
    def release(self, owner: str) -> int:
        """Drops everything ``owner`` holds and returns how many claims that was; idempotent."""
        ...
    def held(self) -> dict[str, list[tuple[str, str]]]:
        """Snapshot ``{owner: [(pattern, mode), ...]}`` in acquisition order."""
        ...'''),
    ("AimdLimiter", '''@final
class AimdLimiter:
    """Effective-parallelism limiter with the once-per-burst gate and the failure-streak circuit, on the caller's clock.

    ``now`` and ``submitted_at`` are monotonic seconds, finite and in [0, 1e9]. ``ValueError`` unless ``1 <= min_n <= max_n``,
    ``cooldown_s`` is finite and >= 0 and ``retry_cap_s`` is finite and > 0. ``streak_threshold`` <= 0 turns the circuit off. Thread-safe."""

    def __new__(cls, max_n: int, min_n: int, cooldown_s: float, retry_cap_s: float, streak_threshold: int) -> Self: ...
    def current(self) -> int: ...
    def on_success(self, now: float) -> bool:
        """True when the limit grew (it never does during a cooldown)."""
        ...
    def on_rate_limit(self, now: float, retry_after_s: float | None = None) -> bool:
        """A bare signal: halves on every call, no burst dedupe. True when the limit dropped."""
        ...
    def on_failure(self, now: float, task_id: str) -> bool:
        """A failure that is not a rate limit. True when it tripped the streak circuit and halved the limit."""
        ...
    def on_burst_hit(self, submitted_at: float, now: float, retry_after_s: float | None = None) -> bool:
        """A rate-limit hit through the once-per-burst gate. True when the limit dropped; False for the same burst and for a hit at the floor."""
        ...'''),
    ("Governor", '''@final
class Governor:
    """Resource governor shared by every ``ChatPool`` built over it, with the default configuration. Thread-safe.

    ``reserve_budget`` is the wire call: a refusal returns ``granted`` False with zero amounts and never raises.
    ``reserve_budget_checked`` raises ``ValueError`` with the wire code of the refusal. Amounts that are negative or
    non-finite are ``E-INPUT``."""

    def __new__(cls) -> Self: ...
    def reserve_budget(
        self, session_id: str, thread_id: str, tokens: int, wall_time_ms: int, tool_calls: int, cost_usd: float
    ) -> dict[str, object]:
        """Wire reservation. The grant as a dict (``granted``, ``tokens_granted``, ``wall_time_ms_granted``,
        ``tool_calls_granted``, ``cost_usd_granted``); a refusal is ``granted`` False and never raises. ``ValueError``
        (``E-INTERNAL``) is raised only if the governor call does not complete on its first poll, which the governor's reserve
        path never does."""
        ...
    def reserve_budget_checked(
        self, session_id: str, thread_id: str, tokens: int, wall_time_ms: int, tool_calls: int, cost_usd: float
    ) -> dict[str, object]:
        """Checked reservation. The grant as a dict on success. ``ValueError`` on refusal: ``E-INPUT`` for a missing id
        or a bad amount, ``E-TIMEOUT`` when a session, thread or global cap would be exceeded, ``E-CAPACITY`` for a rate
        limit. No budget changes on a refusal."""
        ...
    def release_budget(
        self, session_id: str, thread_id: str, tokens: int, wall_time_ms: int, tool_calls: int, cost_usd: float
    ) -> None:
        """Returns an earlier reservation's amounts. ``ValueError`` (``E-INPUT``) for a negative or non-finite amount, and
        ``ValueError`` (``E-INTERNAL``) when the session and thread pair holds no reservation. A refused release changes nothing."""
        ...
    def budget_snapshot(self, session_id: str) -> dict[str, object]:
        """The used and remaining amounts of ``session_id`` (``tokens_used``, ``wall_time_ms_used``, ``tool_calls_used``,
        ``cost_usd_used`` and the four ``*_remaining`` keys). ``ValueError`` (``E-INPUT``) before the session's first
        reservation."""
        ...'''),
    ("_ShutdownReport", '''class _ShutdownReport(TypedDict):
    """The report returned by ``ChatPool.shutdown``."""
    flushed: list[tuple[str, str]]
    dropped: list[tuple[str, str]]
    abandoned: list[tuple[str, str]]
    cancelled: list[tuple[str, str]]'''),
    ("ChatPool", '''@final
class ChatPool:
    """Chat-thread pool over a ``Governor``: a bounded queue per thread and a fixed set of workers.

    Each thread has one message in flight at a time, so its messages run in FIFO order. Message ids are unique per thread:
    a queued or in-flight id is always refused as already accepted, and a finished id is refused inside ``dedupe_window``;
    a message id reused on another thread is a new message. Warm parked threads do not count
    against ``max_threads``. Only the built-in executor runs; no Python callable runs on a worker (DEC-5). This binding does
    not reach the scheduler, so it takes no lease (DEC-4). Every error is a ``ValueError`` whose text starts with its wire
    code. Dropping the last reference stops the pool, waiting at most ``drop_grace_ms`` (default 2000) for its workers; ``shutdown`` reports
    instead."""

    def __new__(
        cls,
        governor: Governor,
        workers: int = 4,
        per_thread_queue: int = 64,
        dedupe_window: int = 256,
        max_threads: int = 30,
        warm_pool_size: int = 5,
        drop_grace_ms: int = 2000,
    ) -> Self:
        """``dedupe_window`` must be greater than ``per_thread_queue`` (DD-16); a pool that breaks this rule is refused as an
        invalid configuration (``ValueError``, ``E-INPUT``). A count or ``drop_grace_ms`` of zero, or ``workers`` above 256,
        is refused the same way; ``E-INTERNAL`` when the OS refuses a worker thread. ``drop_grace_ms`` is the milliseconds
        dropping the pool waits for its workers before detaching the ones still running; a dropped pool returns within that
        bound."""
        ...
    def open_thread(self, thread_id: str, subagent_type: str) -> None:
        """Opens a live thread. ``E-INPUT`` when a live thread holds the id; ``E-CAPACITY`` at ``max_threads`` and after ``shutdown``."""
        ...
    def close_thread(self, thread_id: str) -> None:
        """Closes a live thread. ``E-INPUT`` for an id that is not live; ``E-CAPACITY`` while it has queued or running work."""
        ...
    def submit(self, thread_id: str, msg_id: str, session_id: str, payload: bytes) -> tuple[str, int, ChatTicket | None]:
        """Queues one message and returns ``(outcome, seq, ticket)``. ``outcome`` is ``"enqueued"`` with a ticket, or
        ``"already_accepted"`` with ``None`` when ``msg_id`` is queued or in flight on the thread, or inside its dedupe window. ``E-CAPACITY`` when the queue
        is full (nothing is enqueued) or the pool is shutting down; ``E-INPUT`` when the thread is not live."""
        ...
    def cancel_message(self, thread_id: str, msg_id: str) -> str:
        """``"removed_queued"`` when the message was queued and never runs; ``"signalled_in_flight"`` when a worker is running
        it, and its ticket completes ``cancelled``. ``E-INPUT`` for an unknown thread or a message that is neither queued nor
        running (including one already completed)."""
        ...
    def cancel_thread(self, thread_id: str) -> dict[str, list[tuple[str, str]]]:
        """Cancels every message of a thread: ``{"removed": [...], "signalled": [...]}`` as ``(thread_id, msg_id)`` pairs.
        ``E-INPUT`` for a thread that is not live."""
        ...
    def shutdown(self, grace_ms: int) -> _ShutdownReport:
        """Stops intake and reports every message queued or in flight at the call, as ``(thread_id, msg_id)`` pairs under
        ``"flushed"`` (finished within ``grace_ms``), ``"dropped"`` (still queued at the deadline), ``"abandoned"`` (still
        running at the deadline) and ``"cancelled"`` (queued messages cancelled while shutdown waited). Dropped and abandoned
        tickets complete ``failed`` with ``E-CAPACITY``. Releases the GIL while it waits."""
        ...
    def __enter__(self) -> Self:
        """Returns the pool, so that ``with ChatPool(...) as pool:`` binds it."""
        ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> bool:
        """Shuts the pool down with ``drop_grace_ms``, as ``shutdown`` does. Returns ``False``, so an exception propagates."""
        ...'''),
    ("ChatTicket", '''@final
class ChatTicket:
    """Outcome handle of one accepted message. ``ChatPool.submit`` returns it; Python cannot build one."""

    def wait(self, timeout_ms: int) -> dict[str, object]:
        """Waits up to ``timeout_ms`` and returns ``{"status", "payload", "code"}``: ``status`` is ``"ok"`` (``payload`` bytes,
        ``code`` None), ``"failed"`` (``code`` the wire code), ``"cancelled"`` or ``"pending"``. A timeout does not cancel
        the message. Releases the GIL while it waits."""
        ...'''),
    ("GraphReport", '''@final
class GraphReport:
    """Validated graph report returned by ``graph_validate``. Frozen; every field is read-only."""

    @property
    def node_count(self) -> int: ...
    @property
    def edge_count(self) -> int: ...
    @property
    def order(self) -> list[str]: ...
    @property
    def legacy_fallback(self) -> bool: ...
    @property
    def api_version(self) -> str: ...
    @property
    def submission_id(self) -> str: ...'''),
    ("graph_api_version", '''def graph_api_version() -> str:
    """The graph family version (``"graph/1"``)."""
    ...'''),
    ("graph_validate", '''def graph_validate(nodes: list[str], edges: list[tuple[str, str]], *, legacy_fallback: bool = ...) -> GraphReport:
    """Validate the graph and return the topological order in a ``GraphReport``."""
    ...'''),
    ("graph_schedule", '''def graph_schedule(nodes: list[str], edges: list[tuple[str, str]], *, legacy_fallback: bool = ...) -> list[str]:
    """The topological dispatch order of the graph."""
    ...'''),
    ("graph_submit", '''def graph_submit(nodes: list[str], edges: list[tuple[str, str]], *, legacy_fallback: bool = ...) -> str:
    """Validate the graph and return the deterministic submission receipt."""
    ...'''),
    ("registry_lookup", '''def registry_lookup(name: str) -> str | None:
    """The version of a known registry family, or ``None`` for an unknown name."""
    ...'''),
    ("error_from_py", '''def error_from_py(exc: BaseException) -> str:
    """The wire string for a Python exception, mapped via the bridge error table."""
    ...'''),
    ("be_api_version", '''def be_api_version() -> str:
    """The backend route family version (``"be/1"``)."""
    ...'''),
    ("be_route_norm", '''def be_route_norm(path: str) -> str:
    """The normalized route shape: placeholders collapsed to ``{}``, query stripped, trailing slash removed."""
    ...'''),
    ("be_openapi_path_params", '''def be_openapi_path_params(template: str) -> dict[str, object]:
    """The ``{params, param_count, duplicates}`` report for an OpenAPI path template; ``NativeInputError`` for a bad shape."""
    ...'''),
    ("be_route_collision", '''def be_route_collision(routes: list[dict[str, str]]) -> dict[str, object]:
    """The ``{routes_checked, collision_count, collisions}`` report for route entries; ``NativeInputError`` for a bad shape."""
    ...'''),
    ("native_api_version", '''def native_api_version() -> str:
    """The ``swarm._native`` module version (``"native/1"``), checked by ``swarm._native_loader.load_native``."""
    ...'''),
    ("CircuitBreakerRegistry", '''@final
class CircuitBreakerRegistry:
    """Thread-safe, keyed circuit-breaker registry (``gsd_failure::BreakerRegistry``).

    ``failure_threshold`` consecutive failures open a key's circuit; after ``cooldown_ms`` one half-open trial call
    is admitted. A successful trial closes the circuit; a failed trial or failure while open restarts the cooldown.
    Read-only calls (``state``, ``snapshot``, ``snapshots``, ``retry_after_ms``) never advance the state machine."""

    def __new__(cls, failure_threshold: int = 5, cooldown_ms: int = 30000) -> Self: ...
    def allow(self, key: str) -> bool:
        """Admit one call for ``key``; ``False`` when the circuit refuses it."""
        ...
    def record_success(self, key: str) -> None:
        """Record a successful call, closing the circuit."""
        ...
    def record_failure(self, key: str) -> None:
        """Record a failed call, opening the circuit at the threshold."""
        ...
    def state(self, key: str) -> str:
        """``"closed"``, ``"open"`` or ``"half_open"`` (read-only)."""
        ...
    def retry_after_ms(self, key: str) -> int:
        """Remaining cooldown in milliseconds (``0`` unless open)."""
        ...
    def reset(self, key: str) -> None:
        """Reset ``key`` to closed with zeroed counters."""
        ...
    def snapshot(self, key: str) -> dict[str, object]:
        """Snapshot dict for ``key``."""
        ...
    def snapshots(self) -> list[dict[str, object]]:
        """Snapshot dicts for every tracked key, sorted by key."""
        ...'''),
]

EXPORTED_NAMES: tuple[str, ...] = tuple(name for name, _ in _BLOCKS if not name.startswith("_"))


def render_stub() -> str:
    """Render the full stub text from the template blocks (byte-stable)."""
    all_lines = "".join(f'    "{name}",\n' for name in EXPORTED_NAMES)
    rendered = _HEADER + "__all__ = [\n" + all_lines + "]\n\n" + "\n\n".join(block for _, block in _BLOCKS) + "\n"
    ast.parse(rendered, filename="swarm/_native.pyi")  # a template typo fails loudly here
    return rendered


def check_stub(path: Path = STUB_PATH) -> list[str]:
    """Return drift descriptions for ``path`` vs the rendered template ([] = clean)."""
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    if current == render_stub():
        return []
    return [f"{path} differs from scripts/_gen_native_stub.py render (run it without --check to regenerate)"]


def _exact_install_hint() -> str | None:
    """The loader's exact missing-module install hint, read without importing the package."""
    try:
        spec = importlib.util.spec_from_file_location(
            "_swarm_native_loader_hint", ROOT / "swarm" / "_native_loader.py"
        )
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        hint = getattr(mod, "_INSTALL_HINT", None)
        return hint if type(hint) is str else None
    except Exception:
        return None


def _load_runtime_module() -> ModuleType | None:
    """Load the built extension for ``dir()`` probing, or None when not installed.

    Uses only the normal ``swarm._native`` import (which runs the package
    import and ``_native_loader`` version handshake); a ``swarm/_native*.so``
    beside the stub is never exec'd directly. Only a genuinely absent
    extension (``ModuleNotFoundError`` for ``swarm._native``, or the loader's
    exact missing-module install hint raised while importing the package)
    returns None; a broken extension (``RuntimeError`` from init, undefined
    symbols, version mismatch) propagates so ``--check`` fails closed
    instead of silently skipping reconciliation."""
    try:
        return importlib.import_module("swarm._native")
    except ModuleNotFoundError as exc:
        if exc.name == "swarm._native":
            return None
        raise
    except ImportError as exc:
        # Only the exact install hint for a genuinely missing module is
        # "absent". A hint-prefixed wrapper (broken/stale binary) or a
        # NativeVersionMismatchError must propagate, never look absent.
        if type(exc).__name__ == "NativeVersionMismatchError":
            raise
        hint = _exact_install_hint()
        if (hint is not None and str(exc) == hint) or str(exc) == "No module named 'swarm._native'":
            return None
        raise


def probe_runtime_names() -> frozenset[str] | None:
    """Public ``dir()`` names of the built extension, or None when not importable."""
    module = _load_runtime_module()
    if module is None:
        return None
    return frozenset(name for name in dir(module) if not name.startswith("_"))


def _strip_rust_comments_and_strings(text: str) -> str:
    """Blank Rust comments and string/char literals (preserving newlines).

    A commented-out or quoted registration must not count as a live call.
    Handles line/block comments (nested), normal and raw strings, and
    char literals — while leaving lifetimes (``'a``) untouched.
    """
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            depth = 1
            out.append("  ")
            i += 2
            while i < n and depth:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    out.append("  ")
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    out.append("  ")
                    i += 2
                else:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
            continue
        # Raw string: r"..." / r#"..."# / br"..." / r##"..."##
        # Only at a token boundary: the r/br must not be the tail of an
        # identifier (e.g. the r in bar"..." is not a raw-string prefix).
        raw_hashes = -1
        raw_start = i
        probe = i
        if i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
            probe = n
        if probe < n and text[probe] == "b":
            probe += 1
        if probe < n and text[probe] == "r":
            j = probe + 1
            hashes = 0
            while j < n and text[j] == "#":
                hashes += 1
                j += 1
            if j < n and text[j] == '"':
                raw_hashes = hashes
                raw_start = j
        if raw_hashes >= 0:
            terminator = '"' + "#" * raw_hashes
            end = text.find(terminator, raw_start + 1)
            stop = n if end < 0 else end + len(terminator)
            out.append("".join("\n" if c == "\n" else " " for c in text[i:stop]))
            i = stop
            continue
        if ch == '"':
            out.append('"')
            i += 1
            while i < n:
                c = text[i]
                out.append("\n" if c == "\n" else " ")
                i += 1
                if c == "\\" and i < n:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
                elif c == '"':
                    break
            continue
        if ch == "'":
            # Char literal `'x'` / `'\n'` vs lifetime `'a` / `'static`.
            j = i + 1
            if j < n and text[j] == "\\":
                # Deterministic escape parse (\n, \', \xHH, \u{...}): the
                # closing quote must follow the full escape, never a
                # windowed search that can cross into a following literal.
                k = j + 1
                end = -1
                if k + 1 < n and text[k] == "u" and text[k + 1] == "{":
                    brace = text.find("}", k + 2)
                    if brace > 0 and brace + 1 < n and text[brace + 1] == "'":
                        end = brace + 1
                elif k < n:
                    esc_end = k + 3 if text[k] == "x" else k + 1
                    if (
                        esc_end < n
                        and text[esc_end] == "'"
                        and (text[k] != "x" or all(c in "0123456789abcdefABCDEF" for c in text[k + 1 : esc_end]))
                    ):
                        end = esc_end
                if end > 0 and "\n" not in text[i : end + 1]:
                    out.append("'" + " " * (end - i - 1) + "'")
                    i = end + 1
                    continue
            elif j + 1 < n and text[j + 1] == "'":
                out.append("' '")
                i = j + 2
                continue
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _rust_registers_native_api_version() -> bool:
    """True only for a live registration: an unconditional ``m.add_function`` call
    directly in the ``#[pymodule] fn _native`` body (brace depth 1, no ``#[cfg]``
    guard, not after an unconditional ``return``/panic). Text in comments/strings,
    in another (possibly unreachable) function, in a nested block such as
    ``if false { ... }``, or after ``return`` does not count."""
    try:
        text = NATIVE_LIB_RS.read_text(encoding="utf-8")
    except OSError:
        return False
    stripped = _strip_rust_comments_and_strings(text)
    fn_matches = list(re.finditer(r"\bfn\s+_native\s*\(", stripped))
    if len(fn_matches) != 1:
        return False  # missing, or duplicate/shadowing module-init definitions: fail closed
    fn = fn_matches[0]
    open_brace = stripped.find("{", fn.end())
    if open_brace < 0:
        return False
    depth = 0
    close_brace = -1
    for i in range(open_brace, len(stripped)):
        if stripped[i] == "{":
            depth += 1
        elif stripped[i] == "}":
            depth -= 1
            if depth == 0:
                close_brace = i
                break
    if close_brace < 0:
        return False
    body = stripped[open_brace + 1 : close_brace]
    for match in re.finditer(
        r"\bm\.add_function\s*\(\s*wrap_pyfunction!\s*\(\s*native_api_version\s*[,)]", body
    ):
        prefix = body[: match.start()]
        if prefix.count("{") - prefix.count("}") != 0:
            continue  # nested in a block (if false, loop, closure, inner fn, ...)
        tail = prefix.rsplit(";", 1)[-1]
        if "#[cfg" in tail.replace(" ", "") or "#[cfg_attr" in tail.replace(" ", ""):
            continue  # conditionally compiled out (incl. blank-line gaps after the attr)
        # Conditional early exit in a preceding statement (`if cfg!(...) { return .. }`,
        # `if x { panic!(..) }`, bare block) makes the registration conditional;
        # macro-wrapped exits (`bail!`, `return_or!`, ...) fail closed too. Returns
        # inside closures/inner fns in the header are not outer exits.
        _exit = r"\breturn\b|\b(?:panic|unreachable|todo|unimplemented|abort)!\s*\("
        _conditional_exit = False
        for _blk in re.finditer(r"\{", prefix):
            _depth, _end = 0, -1
            for _i in range(_blk.start(), len(prefix)):
                if prefix[_i] == "{":
                    _depth += 1
                elif prefix[_i] == "}":
                    _depth -= 1
                    if _depth == 0:
                        _end = _i
                        break
            if _end < 0 or not re.search(_exit, prefix[_blk.start() : _end]):
                continue
            _hdr_start = max(prefix.rfind(";", 0, _blk.start()), prefix.rfind("}", 0, _blk.start())) + 1
            _hdr = prefix[_hdr_start : _blk.start()]
            if re.search(r"\bfn\b|\|\||\|[^|]*\|", _hdr):
                continue  # closure/inner-fn return, not an outer early exit
            if not _hdr.strip() or re.search(r"\b(?:if|else|match|while|for|loop)\b|cfg!|=\s*$", _hdr):
                _conditional_exit = True
                break
        if _conditional_exit or re.search(r"\b\w*(?:return|panic|abort|exit|bail|fail)\w*\s*!", "".join(c for c in prefix if c not in "{}")):
            continue
        # Flatten depth-0 text (drop nested-block contents) and reject code
        # made unreachable by an earlier unconditional return/panic.
        flat: list[str] = []
        inner = 0
        for ch in prefix:
            if ch == "{":
                inner += 1
            elif ch == "}":
                inner = max(0, inner - 1)
            elif inner == 0:
                flat.append(ch)
        flat_text = "".join(flat)
        if re.search(r"\breturn\b", flat_text) or re.search(
            r"\b(?:panic|unreachable|todo|unimplemented)!\s*\(", flat_text
        ):
            continue
        # Fail-closed catch-all (F-19): blank closure/inner-fn bodies (their
        # returns are not outer exits), then any remaining return, diverging
        # macro, process::exit, or guaranteed-diverging Err(...)? anywhere
        # in the prefix -- macro blocks, match arms, later nested blocks --
        # makes the registration unproven-unconditional. Generic foo()? is
        # reachable and does not reject (the real prefix is full of it).
        _probe_chars = list(prefix)
        for _blk in re.finditer(r"\{", prefix):
            _d, _e = 0, -1
            for _i in range(_blk.start(), len(prefix)):
                if prefix[_i] == "{":
                    _d += 1
                elif prefix[_i] == "}":
                    _d -= 1
                    if _d == 0:
                        _e = _i
                        break
            if _e < 0:
                continue
            _hs = max(prefix.rfind(";", 0, _blk.start()), prefix.rfind("}", 0, _blk.start())) + 1
            if re.search(r"\bfn\b|\|\||\|[^|]*\|", prefix[_hs : _blk.start()]):
                for _i in range(_blk.start(), _e + 1):
                    if _probe_chars[_i] != "\n":
                        _probe_chars[_i] = " "
        _probe_text = "".join(_probe_chars)
        if re.search(
            r"\breturn\b|\b(?:panic|unreachable|todo|unimplemented|abort)\s*!\s*\("
            r"|\bprocess\s*::\s*exit\s*\(|\bexit\s*\("
            r"|\bErr\b(?:\s*::\s*<[^;{}]*>)?\s*\([^;{}]*\)\s*\?"
            r"|\b\w*(?:bail|fail)\w*\s*!",
            _probe_text,
        ):
            continue
        return True
    return False


def reconcile_runtime(runtime_names: frozenset[str]) -> list[str]:
    """Unexplained template-vs-runtime export deltas ([] = fully reconciled).

    ``native_api_version`` missing from a stale binary is explained only while
    the Rust source registers it (CI rebuild closes the gap)."""
    template = frozenset(EXPORTED_NAMES)
    explained_missing: frozenset[str] = frozenset()
    if "native_api_version" not in runtime_names and _rust_registers_native_api_version():
        explained_missing = frozenset({"native_api_version"})
    return sorted((runtime_names - template) | ((template - runtime_names) - explained_missing))


def _report_reconciliation() -> list[str]:
    runtime = probe_runtime_names()
    if runtime is None:
        print("runtime probe: swarm._native not importable here; reconciliation unavailable", file=sys.stderr)
        return []
    unexplained = reconcile_runtime(runtime)
    if unexplained:
        print(f"runtime probe: UNEXPLAINED export delta vs template: {unexplained}", file=sys.stderr)
    elif "native_api_version" not in runtime:
        print("runtime probe: native_api_version absent from this (stale, pre-rebuild) binary; "
              "explained by crates/gsd-python/src/lib.rs registration, closed by the CI rebuild")
    else:
        print(f"runtime probe: dir() matches stub __all__ ({len(runtime)} names)")
    return unexplained


def main(argv: list[str]) -> int:
    check = "--check" in argv
    rendered = render_stub()
    current = STUB_PATH.read_text(encoding="utf-8") if STUB_PATH.exists() else ""
    if check:
        if current != rendered:
            print(f"DRIFT: {STUB_PATH} is not what scripts/_gen_native_stub.py generates; "
                  "run it without --check", file=sys.stderr)
            return 1
        print(f"OK: {STUB_PATH} matches the generator template")
        # --check also fails on an unexplained template-vs-runtime delta
        # when a built extension is importable here; with no runtime it
        # stays a stub-drift-only check.
        if _report_reconciliation():
            return 1
        return 0
    if current == rendered:
        print(f"unchanged: {STUB_PATH}")
    else:
        STUB_PATH.write_text(rendered, encoding="utf-8")
        print(f"wrote {STUB_PATH}")
    _report_reconciliation()  # warn-only here: regeneration succeeded
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
