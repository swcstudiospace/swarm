"""SP-4 substrate profile: scheduling inputs and lane rights from the fabric.

The scheduler's planning inputs come from Substrate fabric surfaces instead
of local files: the frontier cross-check (``swarm.fabric.check_frontier``),
the cross-project corpus (``swarm.cross_project_corpus.fetch_corpus``) and
wave ordering (``swarm.fabric.order_wave``). Lane checkpoints are Substrate
loop citizens: they are recorded only under a live index lease and carry the
lease fencing token. Fabric steering commands are honoured with local-equal
authority: a command's ``source`` never changes its weight. Cross-session
lane claims use Timescale-index lease semantics (grant-or-refuse per node,
``lease_id`` fencing) via :class:`IndexTransport`; a production transport
over the real fabric must be injected by the orchestrator — no store client
or key is read here, and :func:`build_client` honestly surfaces
``LeaseClient.from_substrate()``'s E-DEP when no generic transport exists.

The two failure modes are deliberately asymmetric: an absent fabric degrades
(local governs — the established ``fabric`` semantic), while a lost lease
stops driving (fail-closed). Stdlib-only, typed. Sibling ``swarm`` imports
are lazy so this module also loads standalone via
``importlib.util.spec_from_file_location`` without importing the
``swarm.profiles`` package.
"""

from __future__ import annotations

import statistics
import time
from typing import Any, Callable, Mapping

__all__ = [
    "FRONTIER_OBSERVED",
    "STEERING_RECEIVED",
    "LEASE_ACQUIRED",
    "LEASE_CONTESTED",
    "CHECKPOINT_TAKEN",
    "PLAN_ADJUSTED_BY_SIGNAL",
    "STATES",
    "SteeringError",
    "LeaseLost",
    "NotDriving",
    "plan_wave",
    "observe_frontier",
    "apply_steering",
    "IndexTransport",
    "LaneSession",
    "build_client",
]

FRONTIER_OBSERVED = "FRONTIER_OBSERVED"
STEERING_RECEIVED = "STEERING_RECEIVED"
LEASE_ACQUIRED = "LEASE_ACQUIRED"
LEASE_CONTESTED = "LEASE_CONTESTED"
CHECKPOINT_TAKEN = "CHECKPOINT_TAKEN"
PLAN_ADJUSTED_BY_SIGNAL = "PLAN_ADJUSTED_BY_SIGNAL"

STATES: tuple[str, ...] = (
    FRONTIER_OBSERVED,
    STEERING_RECEIVED,
    LEASE_ACQUIRED,
    LEASE_CONTESTED,
    CHECKPOINT_TAKEN,
    PLAN_ADJUSTED_BY_SIGNAL,
)

_STEERING_OPS = frozenset({"prioritize", "drop", "reorder"})


class SteeringError(ValueError):
    """An invalid steering command: the whole batch is rejected, nothing applied."""


class LeaseLost(RuntimeError):
    """Driving stopped because the lease was lost (fail-closed)."""


class NotDriving(RuntimeError):
    """Driving was attempted without a held lease (never acquired/contested)."""


# ---- lazy sibling surfaces (standalone-load safe) --------------------------


def _fabric() -> Any:
    import swarm.fabric as fabric

    return fabric


def _corpus() -> Any:
    import swarm.cross_project_corpus as cross_project_corpus

    return cross_project_corpus


def _lease_contract() -> Any:
    import swarm.lease_contract as lease_contract

    return lease_contract


class _UnavailableFabric:
    """Honest degradation when a sibling surface is not importable."""

    def check_frontier(self, graph_id: str, local_ready_ids: Any, env: Any = None) -> dict[str, Any]:
        local = sorted({str(node) for node in (local_ready_ids or []) if node})
        return {"status": "fabric-absent", "fabric_ready": [], "local_ready": local, "drift": None, "health": {}}

    def order_wave(self, task_ids: Any, estimates: Any) -> tuple[list[str], Any]:
        ids = list(task_ids or [])
        timed = [(node_id, self._seconds(node_id, estimates)) for node_id in ids]
        ordered = [node_id for node_id, _ in sorted(timed, key=lambda pair: -pair[1])]
        return ordered, max((seconds for _, seconds in timed), default=0)

    def estimate_for(self, node_id: str, estimates: Any) -> dict[str, Any]:
        return {"seconds": self._seconds(node_id, estimates), "source": "recorded" if (estimates or {}).get(node_id) is not None else "default"}

    @staticmethod
    def _seconds(node_id: str, estimates: Any) -> Any:
        entry = (estimates or {}).get(node_id)
        value = entry.get("seconds") if isinstance(entry, Mapping) else entry
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            return 300
        return value

    def collect_degradations(self, *records: Any) -> list[dict[str, str]]:
        return []

    def frontier_line_for(self, check: Any) -> str:
        return "fabric frontier: absent"


class _UnavailableCorpus:
    def fetch_corpus(self, env: Any = None, *, use_cache: bool = True) -> dict[str, Any]:
        return {"available": False, "samples": {}, "provenance": {}}


def _fabric_surface() -> Any:
    try:
        return _fabric()
    except Exception:  # noqa: BLE001 - honest degradation, never a halt
        return _UnavailableFabric()


def _corpus_surface() -> Any:
    try:
        return _corpus()
    except Exception:  # noqa: BLE001 - honest degradation, never a halt
        return _UnavailableCorpus()


# ---- frontier observation ---------------------------------------------------


def observe_frontier(graph_id: str, local_ready_ids: Any, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Cross-check the fabric frontier; the observation state is FRONTIER_OBSERVED."""
    check = _fabric_surface().check_frontier(graph_id, local_ready_ids, env)
    return {"state": FRONTIER_OBSERVED, "graph_id": graph_id, "check": check}


def _median_seconds(samples: Any) -> float | None:
    """Median seconds of corpus samples (bare numbers or ``{"seconds": ...}``)."""
    raws = (sample.get("seconds") if isinstance(sample, Mapping) else sample for sample in samples or [])
    values = [float(raw) for raw in raws if not (isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0)]
    if not values:
        return None
    return float(statistics.median(values))


# ---- planning from fabric inputs --------------------------------------------


def plan_wave(
    graph_id: str,
    local_ready_ids: Any,
    estimates: Mapping[str, Any] | None = None,
    archetypes: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    use_corpus: bool = True,
) -> dict[str, Any]:
    """Plan one wave from fabric surfaces; cite every signal that changed it.

    Effective ready set: fabric ready on agree/drift, local ready when the
    fabric is absent. When the corpus is available, its median per archetype
    overrides the local estimate for tasks mapped by ``archetypes``; an
    order change versus the local-only order appends
    ``PLAN_ADJUSTED_BY_SIGNAL`` with ``{"kind": "corpus", ...}`` cited, and
    frontier drift appends the same state with ``{"kind":
    "frontier-drift", ...}`` cited.
    """
    fabric_module = _fabric_surface()
    local_ready = sorted({str(node) for node in (local_ready_ids or []) if node})
    check = fabric_module.check_frontier(graph_id, local_ready, env)
    status = check.get("status") if isinstance(check, Mapping) else "fabric-absent"
    fabric_ready = list(check.get("fabric_ready") or []) if isinstance(check, Mapping) else []
    if status in ("agree", "drift"):
        effective_ready = list(fabric_ready)
    else:
        effective_ready = list(local_ready)

    corpus_record: dict[str, Any] = {"available": False, "samples": {}, "provenance": {}}
    corpus: dict[str, Any] = corpus_record
    if use_corpus:
        try:
            corpus = _corpus_surface().fetch_corpus(env, use_cache=False)
        except TypeError:
            corpus = _corpus_surface().fetch_corpus(env)

    effective_estimates: dict[str, Any] = dict(estimates or {})
    corpus_citations: list[dict[str, Any]] = []
    if isinstance(corpus, Mapping) and corpus.get("available"):
        raw_samples = corpus.get("samples")
        samples: Mapping[str, Any] = raw_samples if isinstance(raw_samples, Mapping) else {}

        corpus_citations = [
            {"kind": "corpus", "node_id": node_id, "archetype": archetype, "seconds": median}
            for node_id, archetype in (archetypes or {}).items()
            if isinstance(archetype, str)
            and archetype in samples
            and (median := _median_seconds(samples.get(archetype))) is not None
            and node_id in effective_ready
        ]
        effective_estimates.update(
            (cite["node_id"], {"seconds": cite["seconds"], "source": "corpus:" + cite["archetype"]})
            for cite in corpus_citations
        )

    local_order, _ = fabric_module.order_wave(local_ready, estimates or {})
    order, predicted = fabric_module.order_wave(effective_ready, effective_estimates)

    states: list[str] = [FRONTIER_OBSERVED]
    signals: list[dict[str, Any]] = []
    if status == "drift":
        states.append(PLAN_ADJUSTED_BY_SIGNAL)
        signals.append({"kind": "frontier-drift", "detail": f"fabric ready {fabric_ready!r} != local ready {local_ready!r}", "fabric_ready": fabric_ready, "local_ready": local_ready})
    if corpus_citations and list(order) != list(local_order):
        states.append(PLAN_ADJUSTED_BY_SIGNAL)
        signals.append({"kind": "corpus", "detail": "corpus medians changed wave order", "citations": corpus_citations})

    line = fabric_module.frontier_line_for(check)
    degradations = fabric_module.collect_degradations(check) if isinstance(check, Mapping) else []
    provenance = corpus.get("provenance") if isinstance(corpus, Mapping) else None
    return {
        "graph_id": graph_id,
        "states": states,
        "signals": signals,
        "local_ready": local_ready,
        "fabric_ready": fabric_ready,
        "effective_ready": effective_ready,
        "estimates": effective_estimates,
        "local_order": list(local_order),
        "order": list(order),
        "predicted_makespan_s": predicted,
        "frontier_line": line,
        "corpus": {"available": bool(isinstance(corpus, Mapping) and corpus.get("available")), "provenance": dict(provenance) if isinstance(provenance, Mapping) else {}},
        "degradations": degradations,
    }


# ---- fabric steering (local-equal authority) --------------------------------

_COMMAND_KEYS = {"prioritize": ("task_id",), "drop": ("task_id",), "reorder": ("order",)}


def _validate_command(index: int, command: Any) -> dict[str, Any]:
    if not isinstance(command, Mapping):
        raise SteeringError(f"command {index}: must be a mapping, got {type(command).__name__}")
    command_id = command.get("id")
    if not isinstance(command_id, str) or not command_id.strip():
        raise SteeringError(f"command {index}: needs a non-blank string id")
    op = command.get("op")
    if op not in _STEERING_OPS:
        raise SteeringError(f"command {command_id}: unknown op {op!r}")
    missing = next((key for key in _COMMAND_KEYS[op] if key not in command), None)
    if missing is not None:
        raise SteeringError(f"command {command_id}: {op!r} needs {missing!r}")
    if op in ("prioritize", "drop"):
        task_id = command.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise SteeringError(f"command {command_id}: task_id must be a non-blank string")
    if op == "reorder":
        wanted = command.get("order")
        if not isinstance(wanted, (list, tuple)) or not all(isinstance(item, str) and item for item in wanted):
            raise SteeringError(f"command {command_id}: order must be a list of task-id strings")
    return dict(command)


def _validate_commands(commands: Any) -> list[dict[str, Any]]:
    if not isinstance(commands, (list, tuple)):
        raise SteeringError(f"steering commands must be a list, got {type(commands).__name__}")
    return [_validate_command(index, command) for index, command in enumerate(commands)]


def apply_steering(record: Mapping[str, Any], commands: Any) -> dict[str, Any]:
    """Apply fabric steering commands with local-equal authority.

    ``source`` on a command never changes its authority. The whole batch is
    validated fail-closed first (``SteeringError`` leaves the record
    untouched); applied commands append ``steering`` signals citing their
    ``id`` and the states ``STEERING_RECEIVED`` + ``PLAN_ADJUSTED_BY_SIGNAL``.
    """
    validated = _validate_commands(commands)
    out: dict[str, Any] = {
        "graph_id": record.get("graph_id"),
        "states": list(record.get("states") or []),
        "signals": list(record.get("signals") or []),
        "local_ready": list(record.get("local_ready") or []),
        "fabric_ready": list(record.get("fabric_ready") or []),
        "effective_ready": list(record.get("effective_ready") or []),
        "estimates": dict(record.get("estimates") or {}),
        "local_order": list(record.get("local_order") or []),
        "order": list(record.get("order") or []),
        "predicted_makespan_s": record.get("predicted_makespan_s"),
        "frontier_line": record.get("frontier_line"),
        "corpus": dict(record.get("corpus") or {}),
        "degradations": list(record.get("degradations") or []),
    }
    if not validated:
        return out
    estimates = out["estimates"]
    order = list(out["order"])

    def apply_command(command: dict[str, Any]) -> dict[str, Any]:
        op = command["op"]
        if op == "prioritize":
            task_id = command["task_id"]
            if task_id in order:
                order.remove(task_id)
                order.insert(0, task_id)
        elif op == "drop":
            task_id = command["task_id"]
            if task_id in order:
                order.remove(task_id)
                if task_id in out["effective_ready"]:
                    out["effective_ready"].remove(task_id)
        elif op == "reorder":
            wanted = [item for item in command["order"] if item in order]
            rest = [item for item in order if item not in wanted]
            order[:] = wanted + rest
        return {"kind": "steering", "id": command["id"], "op": op, "source": command.get("source", "fabric"),
                "detail": f"{op} applied to wave order {out['order']!r}"}

    applied = [apply_command(command) for command in validated]
    out["order"] = order
    out["signals"] = out["signals"] + applied

    out["states"].extend(
        state for state in (STEERING_RECEIVED, PLAN_ADJUSTED_BY_SIGNAL) if state not in out["states"]
    )
    fabric_module = _fabric_surface()
    remaining = [(node_id, fabric_module.estimate_for(node_id, estimates)["seconds"]) for node_id in order]
    out["predicted_makespan_s"] = max((seconds for _, seconds in remaining), default=0)
    return out


# ---- Timescale-index lease semantics ----------------------------------------

Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


class IndexTransport:
    """Grant-or-refuse lease semantics over a shared index dict.

    Models the Timescale index: one holder per node, ``lease_id`` fencing on
    every later call. The same ``index`` dict shared across transports is the
    index namespace — two sessions on one lane see each other. TTL is
    recorded, not expired here; expiry/reaping belongs to the production
    binding (see SUMMARY.md).
    """

    def __init__(self, index: dict[str, Any] | None = None) -> None:
        self.index: dict[str, Any] = index if index is not None else {}
        self._seq = 0

    def __call__(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        node_id = payload.get("node_id")
        session_id = payload.get("session_id")
        if not isinstance(node_id, str):
            return {"ok": False, "reason": "missing-node_id"}
        if op == "graph_claim":
            held = self.index.get(node_id)
            if held is not None and held.get("session_id") != session_id:
                return {"ok": False, "claimed": False, "reason": "held-by:" + str(held.get("session_id"))}
            self._seq += 1
            lease_id = f"{node_id}:{session_id}:{self._seq}"
            ttl = payload.get("ttl_seconds")
            self.index[node_id] = {"session_id": session_id, "lease_id": lease_id, "ttl_seconds": ttl}
            return {"ok": True, "claimed": True, "lease_id": lease_id, "lease": {"lease_id": lease_id}, "ttl_seconds": ttl}
        if op == "graph_heartbeat":
            held = self.index.get(node_id)
            if held is None or held.get("lease_id") != payload.get("lease_id") or held.get("session_id") != session_id:
                return {"ok": False, "reason": "not-holder"}
            return {"ok": True, "lease_id": payload.get("lease_id"), "ttl_seconds": payload.get("ttl_seconds")}
        if op == "graph_release":
            held = self.index.get(node_id)
            if held is None or held.get("lease_id") != payload.get("lease_id") or held.get("session_id") != session_id:
                return {"ok": False, "released": False, "reason": "not-holder"}
            del self.index[node_id]
            return {"ok": True, "released": True}
        if op == "graph_complete":
            held = self.index.get(node_id)
            if held is None or held.get("lease_id") != payload.get("lease_id") or held.get("session_id") != session_id:
                return {"ok": False, "completed": False, "reason": "not-holder"}
            del self.index[node_id]
            return {"ok": True, "completed": True}
        return {"ok": False, "reason": "unknown-op"}


def build_client(transport: Transport | None = None) -> Any:
    """A ``LeaseClient`` over ``transport``; otherwise the substrate factory.

    With no transport, defers to ``LeaseClient.from_substrate()``, which
    raises ``LeaseError`` ``E-DEP`` when ``swarm.substrate_lease`` exposes no
    generic ``(op, payload) -> dict`` transport (verified absent): the caller
    must inject a production transport. No key is read here.
    """
    lease_contract = _lease_contract()
    if transport is not None:
        return lease_contract.LeaseClient(transport)
    return lease_contract.LeaseClient.from_substrate()


# ---- lane sessions: leases, driving, checkpoints ----------------------------


class LaneSession:
    """One session's right to drive one lane under its index lease.

    ``can_drive`` requires a held lease and no recorded loss. A refused (or
    unreachable, or invalid) acquire maps to ``LEASE_CONTESTED`` and never
    drives. A lost heartbeat marks the session lost — fail-closed: ``drive``
    and ``checkpoint`` raise ``LeaseLost`` from then on.
    """

    def __init__(self, lane: str, session_id: str, client: Any, ttl_seconds: int = 900) -> None:
        if not isinstance(lane, str) or not lane:
            raise ValueError("lane must be a non-empty string")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        self.lane = lane
        self.session_id = session_id
        self.client = client
        self.ttl_seconds = ttl_seconds
        self.lease: Any = None
        self.lost = False
        self.states: list[str] = []
        self.checkpoints: list[dict[str, Any]] = []
        self.last_error = ""
        self._seq = 0

    @property
    def can_drive(self) -> bool:
        return self.lease is not None and not self.lost

    def acquire(self) -> str:
        """Claim the lane; return ``LEASE_ACQUIRED`` or ``LEASE_CONTESTED``. Never raises."""
        if self.can_drive:
            return LEASE_ACQUIRED
        if self.lost:
            self.last_error = "lease lost; this session no longer drives"
            if LEASE_CONTESTED not in self.states:
                self.states.append(LEASE_CONTESTED)
            return LEASE_CONTESTED
        try:
            self.lease = self.client.acquire(self.lane, self.session_id, self.ttl_seconds)
        except Exception as exc:  # noqa: BLE001 - denied/unreachable/invalid all contest, never halt
            code = getattr(exc, "code", None)
            self.last_error = f"{code}: {exc}" if code else str(exc)
            if LEASE_CONTESTED not in self.states:
                self.states.append(LEASE_CONTESTED)
            return LEASE_CONTESTED
        self.states.append(LEASE_ACQUIRED)
        return LEASE_ACQUIRED

    def heartbeat(self) -> bool:
        """Beat the lease; ``False`` (and lost) on any refusal/unreachability. Never raises."""
        if self.lease is None:
            return False
        try:
            self.lease = self.client.renew(self.lease)
        except Exception:  # noqa: BLE001 - fail-closed: any loss stops driving
            self.lost = True
            return False
        return True

    def drive(self, work: Callable[[], Any] | None = None) -> Any:
        """Drive the lane; raise ``LeaseLost``/``NotDriving`` without a live lease."""
        if self.lost:
            raise LeaseLost(f"session {self.session_id} lost the lease on lane {self.lane!r}; refusing to drive")
        if not self.can_drive:
            raise NotDriving(f"session {self.session_id} holds no lease on lane {self.lane!r}")
        return work() if work is not None else None

    def checkpoint(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Record a loop-citizen checkpoint under the lease fencing token.

        Raises ``LeaseLost``/``NotDriving`` without a live lease: loop
        citizenship requires fabric rights.
        """
        if self.lost:
            raise LeaseLost(f"session {self.session_id} lost the lease on lane {self.lane!r}; checkpoint refused")
        if not self.can_drive:
            raise NotDriving(f"session {self.session_id} holds no lease on lane {self.lane!r}; checkpoint refused")
        if not isinstance(payload, Mapping):
            raise ValueError("checkpoint payload must be a mapping")
        self._seq += 1
        lease = self.lease
        record: dict[str, Any] = {
            "lane": self.lane,
            "session_id": self.session_id,
            "lease_id": lease.lease_id,
            "rights": "index-lease:" + lease.lease_id,
            "seq": self._seq,
            "at": time.time(),
            "loop_citizen": True,
            "state": dict(payload),
        }
        self.checkpoints.append(record)
        if CHECKPOINT_TAKEN not in self.states:
            self.states.append(CHECKPOINT_TAKEN)
        return record

    def release(self) -> bool:
        """Best-effort release; a failed release still strands driving (lost)."""
        if self.lease is None:
            return False
        lease = self.lease
        self.lease = None
        try:
            self.client.release(lease)
        except Exception:  # noqa: BLE001 - the index may already have moved on
            self.lost = True
            return False
        return True
