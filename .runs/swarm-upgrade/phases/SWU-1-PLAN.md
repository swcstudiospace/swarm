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

## PR 2 design (mapped 2026-12-08 against the real seams)

Formation — scripts/orch_plan.py `run()`:
- After the creation transaction (fresh path) and on the reuse path, form the
  pool: pool_id = f"pool-{prefix}"; lanes = the plan's task ids; waves =
  the custom path's compile_graph waves (suffixes mapped to full task ids)
  or graph_intake.schedule_waves over the plan tasks' depends_on otherwise.
- capacity: new --pool-capacity arg; default = the widest wave (the plan's
  natural parallelism). graph_id = args.graph_id.
- plan["workpool"] and result["workpool"] carry {pool_id, capacity, waves,
  state}. Formation failure propagates (loud) — tasks persist and a re-run
  takes the reuse path, which forms the pool then (self-healing, no silent
  loss). create_workpool is idempotent, so both paths are safe.

Execution — new swarm/workpool_runtime.py:
- sync_pool(store, pool_id) -> Workpool: derive the pool state from lane
  states and walk the FSM (BFS over TRANSITIONS) firing transition_workpool
  per step. Derivation (task LEGAL_TRANSITIONS terminal set = {DONE,
  CANCELLED} — FAILED is NOT terminal, it has a RETRY successor):
  * any lane in {CLAIMED, IN_PROGRESS, IN_REVIEW, CHANGES_REQUESTED} -> RUNNING
  * else any non-terminal lane -> DISPATCHING
  * else (all lanes DONE/CANCELLED) -> COMPLETED, via JOINING
    (all_lanes_terminal then join_complete; cancellations stay visible in
    lane states — join_complete means "the join evaluated")
  * no lanes -> stays FORMED; HELD is sticky (sync never derives out of it);
    pool FAIL stays an explicit actor event (runner error paths), never
    derived from lane states.
  * no legal path -> SwarmError(E_CONTRACT): a real inconsistency, surfaced.
- swarm_run.py calls sync_pool at three existing sync points only (thin
  wiring): when a correlation's run starts, after each task result is
  applied, and at run end. The runner's own scheduling/admission is
  untouched in this PR; capacity enforcement = the pool's recorded capacity
  is passed as the run's max-parallel ceiling when the run targets the
  pool's correlation (verify against resolve_max_parallel at build time).
- Loop-back proof: a lane returning from DONE-adjacent rework
  (CHANGES_REQUESTED -> IN_PROGRESS) while the pool sits in JOINING derives
  DISPATCHING, and the walk fires loop_back — the F1 events name it.
