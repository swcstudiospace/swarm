# Omp plugin reuse guidance — FSM + Graph

Playbook: poteto-mode **investigation**
(`skills/poteto-mode/playbooks/investigation.md`) — read-only
investigation producing a recommendation with tradeoffs; no code
changes in this wave. Standing: SKIP gates/formatters (orchestrator
verifies); do NOT run cargo/pytest.

Normative oracles (cite these, do not duplicate them):

- `swarm/taskstore.py` — `TaskState` (14 states), `LEGAL_TRANSITIONS`
- `swarm/lifecycle.py` — `RunState` (9 states), `RunEvent`,
  `TRANSITIONS`, `can_transition` / `next_state` / `allowed_events`
- `crates/gsd-sched-core/src/graph/state.rs` — `State` (9 node states),
  `LEGAL_TRANSITIONS`, `can_transition` / `NodeState::transition`
- `swarm/graph_planner.py` — `TaskNode`, `_waves`,
  `_find_cycle` / `CycleError`, `plan_graph` / `topological_waves`
- `swarm/tools/a01_tools.py` — `dispatch_batch` (Kahn guard via
  `_unresolved` / `dag_blocked` + per-agent/global caps)
- `swarm/fake_tracker.py` — `FakeTrackerAdapter.create_or_return`
- `swarm/retry.py` — `backoff_s`, `is_transient`

Draft reference (read-only): `.planning/graph-module/OMP-FSM-GRAPH.md`.
Copy no large blocks from the modules above; reuse them by import or
by bridging to `swarm._native` where a Rust twin exists. Python never
re-implements waves/ordering/cycle-detection.

## 1. FSM reuse

### 1.1 States and transitions

- Task Store FSM: `swarm/taskstore.py::TaskState` — `CREATED`,
  `VALIDATED`, `PLANNED`, `CLAIMED`, `IN_PROGRESS`, `IN_REVIEW`,
  `CHANGES_REQUESTED`, `APPROVED`, `DONE`, `BLOCKED`, `FAILED`,
  `RETRY`, `ESCALATED`, `CANCELLED`. Edges: `LEGAL_TRANSITIONS` in the
  same module; `DONE` / `CANCELLED` have no outgoing edges.
- Run FSM (one attempt, a projection over the Task Store, never a
  replacement): `swarm/lifecycle.py::RunState` — `waiting`, `queued`,
  `starting`, `running`, `handing_off`, `completed`, `failed`,
  `cancelled`, `timed_out`. Events: `RunEvent`; edges: `TRANSITIONS`
  (`(state, event) -> next state`). Terminal set: `TERMINAL_STATES`
  (`completed`, `failed`, `cancelled`, `timed_out`).
- Node FSM (scheduler core): `crates/gsd-sched-core/src/graph/state.rs`
  — nine `State` values (`Queued`, `Ready`, `Running`, `Paused`,
  `Succeeded`, `Failed`, `Cancelled`, `TimedOut`, `Skipped`); the
  `LEGAL_TRANSITIONS` table is the single source of truth there.
- Do not invent a third transition table. Omp-shared helpers wrap
  `can_transition` / `transition` semantics against one of the tables
  above, depending on the layer (task orchestration vs run attempt vs
  node scheduling).

### 1.2 Initial and terminal states

- Task Store: initial `CREATED` (entry is creation, not a transition);
  terminal `DONE` / `CANCELLED` (empty outgoing sets in
  `LEGAL_TRANSITIONS`). `SATISFIED_STATES` (`IN_REVIEW`, `APPROVED`,
  `DONE`) marks dependency-satisfied results.
- Run FSM: initial `waiting` (dependencies/input not yet met);
  terminal `TERMINAL_STATES` — no `TRANSITIONS` key leaves a terminal
  state. A retry is a NEW run starting at `queued`, never a backwards
  edge out of a terminal state (mirrors the node-FSM retry rule).
- Node FSM: initial `Queued`; terminal `Succeeded`, `Failed`,
  `Cancelled`, `TimedOut`, `Skipped` (`is_terminal`). Retry is a fresh
  `Queued` `NodeState`, never a backwards transition.

### 1.3 Fail-closed invalid transitions

- Task Store: only A01 (orchestrator) may call `transition`; other
  agents call `report_status`, validated by orchestrator scripts.
  Illegal pairs are refused with typed errors; no state change occurs.
- Run FSM: `swarm/lifecycle.py::next_state` raises
  `SwarmError(E_CONTRACT)` naming state, event, and allowed events on
  any illegal `(state, event)`; `can_transition` returns `False` for
  unknown states/events/`wait_kind` instead of default-allowing.
  `waiting` additionally constrains `DEPS_SATISFIED` to
  `wait_kind="dependency"` and `INPUT_RECEIVED` to `wait_kind="input"`.
- Node FSM: `NodeState::transition` returns
  `Err(TransitionError { from, to })` on illegal pairs with **no state
  change**; unknown states are refused, never coerced.
- Omp reuse rule: check `can_transition` before dispatching, propagate
  the typed refusal (`from`/`to` or `state`/`event`/`allowed`), and
  never branch on detail-text or fall through to an ungoverned path.

### 1.4 Restart persistence

- Persist `(task_id/node_id, state)` per transition (Task Store row /
  `NodeState` host record). On restart: reload the persisted state and
  re-derive readiness from dependencies (`deps Succeeded` → eligible
  for promotion by the caller, never implicit).
- In-flight work (`Running` / `HANDING_OFF`-equivalent) re-queues as
  `Queued` and is re-offered next pass; terminal states are never
  re-emitted.
- Admission re-probes health fresh every pass (no cached health);
  transient probe failure self-heals rather than wedging the queue.

### 1.5 Allowed-plus-declined test pointers

- Run-FSM vectors: `swarm/lifecycle.py::can_transition`,
  `::next_state`, `::allowed_events` — allowed e.g.
  `(waiting, deps_satisfied) -> queued` (with `wait_kind="dependency"`),
  `(running, finish_ok) -> completed`; declined e.g. `(waiting,
  deps_satisfied)` with the wrong/`None` `wait_kind`, any event out of
  a `TERMINAL_STATES` member, unknown state/event (`E_CONTRACT`).
- Task-Store vectors: `swarm/taskstore.py::LEGAL_TRANSITIONS` —
  allowed e.g. `CREATED -> VALIDATED`, `IN_REVIEW -> APPROVED`;
  declined e.g. `DONE -> <anything>`, `SUCCEEDED`-style backwards
  edges; terminal `DONE` / `CANCELLED` map to empty sets.
- Node-FSM vectors: `crates/gsd-sched-core/src/graph/state.rs` tests
  module — allowed `Queued -> Ready`, `Ready -> Running`,
  `Running -> Succeeded`; declined `Queued -> Running` (skip Ready),
  `Succeeded -> Ready` (backwards; retry is fresh `Queued`).
- Graph-level vectors: `tests/test_graph_planner.py`,
  `tests/test_transition_vectors_fresh.py`,
  `tests/test_graph_reuse.py` (this wave's contract pins).

## 2. Graph reuse

### 2.1 Node / edge contracts (`swarm/graph_planner.py::TaskNode`)

- `TaskNode { id, files, dependencies, complexity, priority, duration }`.
  `id` is opaque, non-empty, unique; `files` / `dependencies` accept a
  single string or iterable and are normalised to de-duplicated tuples
  (`_as_str_tuple`); blank entries are refused with `GraphError`.
- Edges are `dependencies` entries: `from` runs only after each dep was
  emitted in an earlier wave. Unknown dependency ids →
  `UnknownDependencyError`; duplicate node ids → `DuplicateNodeError`;
  overlapping `files` within one wave → `FileConflictError`.
- `Assignment { node_id, branch, wave, start, finish, duration, files,
  dependencies }` and `Plan { waves, assignments, makespan, order,
  branches }` are the only scheduling outputs; `order` is wave order,
  `branches` default to `graph/<slug>`.

### 2.2 Traversal order (`swarm/graph_planner.py::_waves`)

- Topological waves: repeatedly emit every node whose dependencies are
  all placed, then remove them. Within a wave sort by
  `(-priority, id)` (`_sort_key`); input insertion order never affects
  output. `topological_waves` / `plan_graph` expose the canonical order.
- Same graph + same inputs = byte-identical waves after canonical
  serialization; a node appears in exactly one wave.

### 2.3 Cycle detection (`swarm/graph_planner.py::_find_cycle` / `CycleError`)

- When no node is progressable, `_waves` calls deterministic DFS
  `_find_cycle` over the remainder (sorted adjacency, sorted start
  order) and raises `CycleError("dependency cycle detected: a -> b ->
  a")` with the cycle path (entry repeated at end).
- Callers surface the path verbatim (`" -> ".join(cycle)`); never
  swallow it into a generic failure. Self-edges and mutual edges are
  cycles, not special cases.

### 2.4 Idempotent execution (`swarm/fake_tracker.py::create_or_return`)

- `FakeTrackerAdapter.create_or_return(*, idempotency_key, fake_id,
  body)`: first write stores the record (`deduped: False`); any replay
  with the same `idempotency_key` returns the stored record
  (`deduped: True`) without a second effect. Lost-reply mode stores
  then raises `E-TIMEOUT`, so the caller's retry proves dedup.
- Missing keys / unknown `fake_id` on `update` → `E-INPUT`; non-`fake://`
  base URLs are refused with `E-DEP` before any byte is sent;
  `FakeNotionAdapter` writes raise `E-POLICY` (read-only context).
- Reuse rule: every at-most-once side effect keys on the idempotency
  key; retries replay the key, never invent a new one.

### 2.5 Bounded fan-out (`swarm/tools/a01_tools.py::dispatch_batch`)

- Each round picks ready tasks by priority (higher first, default 0),
  then input order; per-agent ceiling applies first
  (`swarm.blast_radius.take_agent_slot`, the same function the runner
  uses), then the global cap (`free = global_cap - running_total`).
- Over-ceiling tasks defer with `reason: agent_ceiling` /
  `global_cap`; the result reports `start[]`, `deferred[]`,
  `slots{}`, `global_free`. Missing ceiling, `ceiling < 1`, negative
  running counts, or duplicate ready ids → `INVALID_INPUT`.
- Reuse rule: never dispatch past either cap; same task never starts
  twice in one round; an empty `ready` list is a no-op success.

### 2.6 Partial-failure retry (`swarm/retry.py::backoff_s`)

- `backoff_s(attempt, *, base, cap, jitter, rng)`: `min(cap, base *
  2**(attempt-1))` scaled by `1 +/- jitter`, clamped to `cap`
  (defaults `0.1s` / `5.0s` via `SWARM_RETRY_BASE_S` /
  `SWARM_RETRY_CAP_S`). Attempt is 1-based and clamped; `jitter`
  outside `[0, 1]` and non-positive base/cap raise `ValueError`.
- `is_transient`: `E-TIMEOUT` / `E-DEP` / `E-CAPACITY` / `E-CONTRACT`
  retry; `E-INPUT` / `E-POLICY` never retry; anything else consults
  rate-limit markers in the message.
- Reuse rule: per-node `retry_max` + per-attempt timeout; attempt
  failure re-queues a fresh attempt with capped backoff while budget
  remains; exhaustion is a typed failure, never a silent drop.

## 3. Degraded modes (explicit, never empty-as-healthy)

- **Tracker outage:** queue `pending-sync` locally with capped
  exponential backoff (`swarm/retry.py::backoff_s`; holders keep
  working until lease expiry or server refusal); new acquires wait and
  retry next round. `FakeTrackerAdapter(online=False)` models this by
  raising transient `E-DEP` on writes while reads/seeds still serve
  reconciliation. Never report outage work as succeeded.
- **Backend down:** serve explicit `unavailable` with retry guidance
  (typed `E-DEP` carrying the failing source), never an empty success
  page. An empty graph is an empty plan (`waves == ()`, makespan `0`),
  which is a healthy answer; a down backend is a refused answer.
- Distinguish `probe-unknown` (transient, non-build flows continue,
  builds wait) from hard health failures; rollback in each case is one
  flag back to fail-open/warn-only, with the warn event left on.

## 4. Performance notes

- Bounded fan-out caps (`dispatch_batch` per-agent ceilings + global
  cap) bound concurrency per round; never dispatch an unbounded wave.
- No unbounded traversals: `_waves` is linear in nodes + edges per
  pass; `_find_cycle` runs only when nothing is progressable; admission
  reads registry counts, never walks the FS per admission.
- Prefer `topological_waves` (ids only) over full `plan_graph` when
  assignments/makespan are unneeded; pass a seeded `random.Random` to
  `backoff_s` in tests for deterministic delays.

## 5. No-secrets rule

- No tokens, keys, credentialed URLs, or `*_SECRET` values in docs,
  examples, or committed fixtures. Tracker examples use
  `fake://linear` / `fake://notion` only
  (`swarm/fake_tracker.py::_require_fake_base` denies live hosts).
- Redact before pasting: secret-scanning runs on every docs bundle;
  a leaked credential is a `major` finding and blocks publish.
