# SWU-1 PLAN — The Workpool, first-class (SPE-46130)

GSD phase plan, poteto execution. Playbook: feature. Principles: prove-it-works,
fix-root-causes, sequence-verifiable-units, test-behaviour-not-implementation,
make-operations-idempotent, separate-before-serializing-shared-state.

## Ground truth (forensic, RUNLOG Phase 0 finding 2)
- No workpool object exists. telemetry.py `_document()` projects a run as ONE
  pool record (pool_id == correlation_id) and its docstring reserves `claims`
  "for a future multi-pool scheduler" — this phase is that scheduler object.
- Execution truth = TaskStore (SQLite, tasks/transitions/... tables,
  LEGAL_TRANSITIONS FSM). Waves = graph_intake.schedule_waves (topological
  levels) + graph_compiler. Runtime = scripts/swarm_run.py (A01 runner,
  --max-parallel, substrate leases, gates between rounds).
- FSM tables register in swarm/loop_contract.py (TABLE_IDS, extract_tables,
  build_registry -> loop_contract_registry.json) and emit via
  loop_contract.emit_transition (F1 envelope).

## PR 1 (sub SPE-46130a) — the object, its FSM, its persistence
- swarm/workpool.py: PoolState (formed, dispatching, running, joining,
  completed, held, failed, cancelled), PoolEvent (begin_dispatch,
  lane_running, all_lanes_terminal, join_complete, hold, resume, loop_back,
  fail, cancel), TRANSITIONS in lifecycle.py style; Workpool dataclass
  (pool_id, correlation_id, graph_id, capacity, state, waves, created/updated).
- TaskStore: workpools + workpool_transitions tables (CREATE TABLE IF NOT
  EXISTS pattern); create_pool / get_pool / list_pools / transition_pool
  (guard-checked against TRANSITIONS, appends transition row, emits F1
  envelope event with table swarm.workpool).
- loop_contract: register "swarm.workpool" (TABLE_IDS, TABLE_VERSIONS,
  extract_tables), regenerate loop_contract_registry.json.
- tests/test_workpool.py: FSM legality/illegality, persistence round-trip,
  event emission shape, idempotent create (same pool_id returns existing —
  the orch_plan IntegrityError lesson from Prompt 2 §1).
- Verify: pytest tests/test_workpool.py tests/test_loop_contract.py
  tests/test_fsm_conformance.py; ruff.

## PR 2 (sub SPE-46130b) — decomposition + lane execution wiring
- form_workpool(store, correlation_id, capacity=None): groups the
  correlation's planned tasks into a pool; waves computed from depends_on
  via graph_intake.schedule_waves over the task DAG (typed refusal on
  cycle/dangling, inherited); capacity = min(requested, host admission cap
  from host_admission when available).
- orch_plan: after a plan is written, form its workpool (fail-open: pool
  formation failure never blocks planning; evented).
- swarm_run: drives pool transitions — formed->dispatching at run start,
  ->running at first dispatch, ->joining when all lanes terminal,
  ->completed at clean finish, ->failed on run failure, loop_back event +
  pool returns to dispatching when a lane goes CHANGES_REQUESTED and its
  dependents re-open. All transitions fail-open wrt the run itself.
- Tests: decomposition of a fixture DAG (waves match schedule_waves),
  capacity cap honoured, loop-back re-opens exactly dependents, runner
  integration on a dry-run fixture.

## PR 3 (sub SPE-46130c) — telemetry from real pools + restart proof
- telemetry.build_snapshot: when workpool records exist for the correlation,
  `pool` is built from the newest pool record (real lanes, claims from lane
  claim state, pool FSM state mapped onto the live vocabulary) and `pools`
  lists every pool; otherwise the legacy projection is byte-identical.
- derive_pool_state(store, pool): recompute pool state from lane task states;
  on read, recorded vs derived disagreement is corrected toward the tasks
  (projection discipline) and evented.
- Proof: scripted real run — fixture DAG (>= 3 concurrent lanes at
  max_parallel 3, one dependency chain, one loop-back) through swarm_run
  --dry-run; the live document + pool record shown in the SUMMARY; restart
  re-derivation test (close/reopen store, derived == recorded).
- Existing telemetry tests stay green (legacy path unchanged when no pool).

## Acceptance (issue done-gate)
One real decomposed task runs as a workpool with >= 3 concurrent lanes,
capacity honoured under a lowered cap, a loop-back re-opening exactly the
dependent lanes, pool state re-derived identically after a restart — all
shown from the pool's own record. PRs at genuine Muse Review 5/5 + CI green.
