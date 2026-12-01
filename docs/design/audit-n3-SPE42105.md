# Audit N3 — Graph model + operations recovery (SPE-42105)

Ref: https://linear.app/swcstudio/issue/SPE-42105/n3-recover-graph-model-and-operations
Date: 2026-12-01 · Wave 2 · read-only audit (no implementation, no tracker writes)
Scope: exactly the three target reads; every claim cites one of them; anything else is `unknown`.

Target reads:

- `T1` = `docs/design/audit-n1-SPE42104.md` (FSM–graph division, D1–D10, PG-1…PG-9, U1–U12)
- `T2` = `.planning/ROADMAP.md` (v2.4, phases 6–15 + 14.1–14.7, `Depends on` edges + status fields)
- `T3` = `contracts/graph-reuse.json` (GraphReuse v1.0.0: single-writer core, screens, oracles, constraints)

## 0. Settled rulings (do not relitigate)

1. **Reliability-first.** Any ambiguity between liveness/progress and correctness resolves toward fail-closed pauses and explicit user decisions (T1 §0.1, PG-1…PG-9).
2. **FSM sole authority.** Only one executor owns transition semantics (who may advance, pause, retry, skip). Graph never advances state on its own. Graph answers only **what-order / what-runs** (ready order, waves); FSM answers **whether-to-advance** (T1 §0.2, D5–D7).
3. **Pauses fixed.** The pause set is closed (T1 §4, PG-1…PG-9). This audit adds no pause kind; partial failure, retry, and replay below route through the existing guards, never around them.
4. **Strict additive.** This doc recovers a model/operations description plus a gap catalog only. It changes no workflow step, no ROADMAP phase, no contract, no gate, no source file.

## 1. Recovered graph model

All identifiers below are T3's own strings unless marked `[T1]`/`[T2]`. Anything not visible in T1–T3 is `unknown` (§5).

### 1.1 Node types

| Node | Fields (exact, T3) | Role |
|---|---|---|
| `TaskNode` (core, `swarm/graph_planner.py`) | fields unknown — export name only | Single-writer core node; constructed by `plan_graph`, ordered by `topological_waves` |
| Graph node (`SCR-task-graph`) | `graph.nodes`, `graph.start_node`, `nodes[].node`, `nodes[].owner`, `nodes[].ready_position`, `nodes[].status` | Phase/task node projection; `ready_position` carries server-computed ready order; renderer never recomputes it |
| Trace record (`SCR-orchestration-trace`) | `receipt.correlation_id`, `receipt.task_id`, `records[].record`, `records[].kind`, `records[].status` | Per-correlation task → plan → result chain node; pass-through ids, no completion implied before the result record exists |
| Parity row (`SCR-parity-verification`) | `coverage.entries`, `coverage.divergence_cases`, `rows[].capability`, `rows[].python`, `rows[].rust`, `rows[].match` | Per-capability native-vs-python outcome node; divergence budget 0 displayed, never recomputed |
| `GraphStatus` / `GraphNodeRow` vocabulary | names only (T3 `reuse_rule`) | Shared render-only vocabulary owned by the core; screens reuse, never redefine |

Status of node internals: **unknown**. T3 names `TaskNode` and its field-carrying projections but ships no schema for `TaskNode` itself in the three reads (`contracts/sc-graph-engine.json`, `contracts/sc-enterprise.json`, `swarm/graph_planner.py`, `tests/test_graph_reuse.py`, `docs/omp-reuse.md §2` are oracles/references only — bodies not read).

### 1.2 Edge types

| Edge | Fields (exact, T3) | Role |
|---|---|---|
| Predecessor link | `graph.predecessor_links`, `nodes[].predecessors` | The dependency edge; sole edge type the task-graph screen renders |
| Correlation chain | `receipt.record_count`, `records[]` shared `correlation_id` (task → plan → result chain) | Trace linkage edge; correlates records for one correlation, not a scheduling dependency |
| Retry / secret aggregates | `coverage.retry_samples`, `coverage.retry_median_divergence_ms`, `coverage.secret_leaks` (count only) | Display-only aggregates on the parity screen; values never rendered for secrets (NFR-S3) |
| ROADMAP `Depends on` [T2] | `Depends on: Phase N` per phase header | Phase-level dependency edge; execution order = numeric ascending after filter [T1 D2] |

No other edge type (conditional, priority-weighted, typed) appears in T1–T3. See §4 G-2.

### 1.3 Dependency representation

- **Canonical form:** predecessor lists (`nodes[].predecessors` + `graph.predecessor_links`) at graph level; `Depends on: Phase N` headers at ROADMAP level [T2, T1 D2].
- **Semantics:** FSM enforces `phase_complete !== true` + `verification_status !== "passed"` filter before running [T1 D2]; graph declares, FSM enforces. Graph never gates advancement by itself (§0.2).
- **Direction:** predecessors point backward (what must complete first); `ready_position` / `topological_waves` point forward (what may run now). Exact serialization (ids vs indices, multi-parent encoding) is **unknown** — no core source or example payload in scope.

### 1.4 DAG construction

- **Constructor:** `plan_graph` in `swarm/graph_planner.py` (T3 `single_writer_core.exports`). Body **unknown** — not in target reads (cf. T1 U1/U2).
- **Inputs (reconstructed, unknown):** presumably a node set plus predecessor lists; T3 does not state the input shape, so the constructor signature is **unknown**.
- **Outputs (pinned by contract):** `graph.nodes`, `graph.start_node`, `graph.predecessor_links`, per-node `ready_position` — server-supplied payloads the screens render read-only.
- **Ownership (file-disjoint, T3):** only the core owns construction; `web/` never builds waves, order, or cycles; `contracts/graph-reuse.json` + two graph-engineering component tests owned by GraphEngSlice; `swarm/graph_planner.py`, `swarm/fsm.py`, `omp/*`, `tests/test_graph_reuse.py` owned by the backend/FSM slice; `docs/*` out of scope for that slice.
- **ROADMAP-level construction [T2]:** phase headers + `Depends on` chains (6→…→15, inserted 14.1–14.7); `discover_phases` filters + sorts numerically [T1 D1]. Whether `plan_graph` consumes ROADMAP phases directly is **unknown**.

### 1.5 Topological order

- **Function:** `topological_waves` in `swarm/graph_planner.py` (T3). Body **unknown**.
- **Contract guarantee:** ready order arrives server-side; renderer never recomputes waves (T3 `single_writer_core.rule` + SCR-task-graph `reuse_rule`).
- **Projection:** `nodes[].ready_position` is the per-node rank the screen renders.
- **ROADMAP analogue [T1 D2/D3]:** numeric-ascending queue after filter; re-filtered each iterate. The mapping between `topological_waves` output and the ROADMAP numeric queue is **unknown**.
- **Stability / determinism:** **unknown** — no tie-break rule, no ordering proof in scope.

### 1.6 Parallel vs sequential scheduling

- **Wave implication (reconstruction, unknown):** waves are the natural parallel-eligibility unit (same wave = no mutual predecessors = may run together; across waves = sequential). T3 never states this explicitly; it follows from the `topological_waves` name + `ready_position` projection. Marked **unknown / working assumption**, not a contract promise.
- **Observed ROADMAP behavior [T1 D3, T2]:** sequential default; pipeline overlap only when `INTERACTIVE` + `dispatch-should-flatten=false` (background plan/execute while next discuss runs; barrier before next plan). No branching/fan-out in the observed ROADMAP graph.
- **FSM authority:** any parallel dispatch still traverses FSM guards (DISPATCH → EXECUTE, HANDLE_BLOCKER on `blocked`) [T1 §3]. Graph proposes eligibility; FSM disposes.
- **Max parallelism, worker pool, backpressure:** **unknown** — absent from T1–T3.

### 1.7 Cycle detection

- **Mechanism:** `CycleError` exported by `swarm/graph_planner.py` (T3). Detection algorithm, error payload, and throw site are **unknown**.
- **Contract posture:** fail-closed — `web/` never detects cycles; unknown screen/state throws (T3 constraints). By §0.1–0.2 a cycle surfaces as a blocker (PG-2) through the FSM, never as silent progress.
- **Pinned behavior (by reference only):** `tests/test_graph_reuse.py` pins cycle detection, wave ordering, idempotent replay, bounded fan-out (T3 oracles) — bodies **unknown**, not read.
- **Recovery path:** **unknown** — no remediate/replan edge in scope; under settled rulings it must route via `handle_blocker` retry/skip/stop (PG-2), not via graph self-repair.

## 2. Operations assessment

Each operation: what T1–T3 establish vs what is unknown. `unknown` is normative — no repo fact beyond the three reads.

| Op | Established (cited) | Unknown / not established |
|---|---|---|
| Traversal | Screens traverse server payloads read-only (`graph.nodes`, `records[]` chain, `coverage.entries`) — T3 | Core traversal order (BFS/DFS/wave-walk), cursor API, pagination: unknown; no traversal function exported beyond `plan_graph`/`topological_waves` |
| Critical path | Not established — no longest-path export, field, or screen in T1–T3 | Method, output shape, tie-breaking: unknown → gap candidate, not a default (see §4 G-7) |
| Fan-out / fan-in | Bounded fan-out pinned by reference (`tests/test_graph_reuse.py`, T3 oracles) — body unknown | Bound value, enforcement point, fan-in join semantics (barrier? quorum? first-wins?): unknown |
| Partial-failure propagation | Fail-closed rendering (unknown screen/state throws; no completion implied before result record; secrets counts-only) — T3; FSM `handle_blocker` + retry ceiling 3 → `needs_human` [T1 PG-2/PG-9] | Per-node failure → wave/successor invalidation rule inside `plan_graph`/waves: unknown; no failure-propagation export |
| Subgraph retry | Gap-closure ≤1 retry + fix-and-retry ceiling 3 are FSM-level retries [T1 §3 ROUTE/GAP_CLOSE, PG-9]; idempotent replay pinned by reference (test file, T3 oracles) — body unknown | True subgraph-scoped retry (re-run a failed wave/sub-DAG without re-running the whole graph): unknown; no retry API in exports |
| Memoization | Not established — no cache/memo export, field, or screen in T1–T3 | Key scheme, invalidation, cross-run reuse: unknown → gap, not a default |
| Ordering guarantee | Server-side ready order via `topological_waves` + `ready_position`; renderers never recompute — T3 | Determinism under ties, stability across re-reads: unknown |
| Dynamic behavior | ROADMAP re-read after each phase catches inserted phases (14.1–14.7) [T1 §5.4, T2] | Whether `plan_graph` supports incremental/dynamic expansion mid-run: unknown → §4 G-3 |

**Assessment summary:** the contract draws a clean, enforceable boundary (core computes; screens render; FSM advances), and names the three load-bearing exports (`TaskNode`, `plan_graph`, `topological_waves`, `CycleError`). Everything past that boundary — algorithms, failure semantics, retry scope, caching, scheduling policy — is **unknown** on the evidence of these three reads and must not be assumed by downstream work.

## 3. FSM–graph authority restatement (from T1, unchanged)

Graph = **what-order / what-runs only** (node set, predecessor edges, wave/ready projection). FSM = **whether-to-advance** (guards, pauses, retries, transitions, persistence). Concretely: `transition.md` after `passed`/human-passed, deferred-verification halt, `handle_blocker` 3-option ask, and append-only STATE writes are FSM acts [T1 D5–D7, §4, §6]; `Depends on` declaration, numeric queue, re-read-for-insertions are graph acts [T1 D1–D2, §5]. Any future graph feature in §4 lands as a **proposal into this authority split**, subject to reliability-first (§0.1) and the closed pause set (§0.3) — never as graph-side state advancement.

## 4. Absent-capability catalog (gaps, not defaults)

Each item is **absent on the evidence of T1–T3** and therefore a gap to propose, never an assumed default. "Absent" means: not named, not exported, not fielded, or named only as an unread oracle reference.

| ID | Capability | Evidence of absence | Gap statement (propose, don't assume) |
|---|---|---|---|
| G-1 | DAG validation (beyond cycle detection) | Exports list only `plan_graph`, `topological_waves`, `CycleError`; no validate/lint export; no validation screen/field in T3 | No contract for orphan nodes, missing `start_node`, dangling predecessors, self-loops, duplicate ids, or empty-graph handling. Any validation rule must be proposed + pinned before code relies on it. |
| G-2 | Conditional edges | Sole edge vocabulary is predecessors / `Depends on`; no condition/predicate/branch field in T3; ROADMAP graph is linear, no branching [T1 §5.2] | No conditional-edge semantics exist. Branching would be a contract change (new edge type + FSM routing rule), not an interpretation of predecessors. |
| G-3 | Dynamic expansion | ROADMAP re-read catches inserted phases [T1 §5.4] but no incremental `plan_graph` API is exported; T3 describes whole-graph server payloads only | Mid-run node/edge insertion into an executing wave plan is unestablished at graph level. ROADMAP insertion ≠ graph dynamic expansion; do not conflate. |
| G-4 | Priority scheduling | No priority/weight/deadline field on any node in T3; no scheduler export; overlap rule is runtime-flag-gated [T1 D3], not priority-driven | No priority exists. Wave order is the only ordering signal; any priority would need a new field + FSM dispatch rule + pause analysis. |
| G-5 | Observability (graph-level) | Only render-only screens (task graph / trace / parity) + STATE/ROADMAP prose projections [T1 §6]; no metrics, spans, timings, or wave-execution logs in T3 | Graph execution observability (per-wave timing, queue depth, stall detection) is absent. Trace screen shows record chains, not runtime telemetry. |
| G-6 | Lineage | Correlation-id chain (`receipt.correlation_id`, task → plan → result) is trace linkage, not data lineage — T3; per-node evidence files (CONTEXT/PLAN/SUMMARY) are FSM persistence [T1 §6] | No artifact→artifact derivation graph, no input-digest propagation, no provenance edge beyond the correlation chain. Lineage must be proposed, not read into `predecessor_links`. |
| G-7 | Replay (graph-level) | Idempotent replay pinned only by unread test reference (T3 oracles); T1 deferred-verification/resume is `--from N` queue resume [T1 PG-2/PG-8], not graph replay | No replay operator (re-walk waves to a prior `ready_position`, deterministic re-execution) is established. Test-reference ≠ verified semantics; body unknown. |
| G-8 | Critical-path / scheduling policy | No longest-path export or field; no policy beyond wave order + sequential-default [§1.6] | Critical-path, earliest-start, slack, and any scheduling optimizer are absent. Do not assume wave order implies critical-path priority. |
| G-9 | Memoization / result caching | No cache export, key, or invalidation rule in T1–T3 | No memoization exists. Cross-run node reuse would be a new contract surface (keys, digests, invalidation) with FSM verification implications. |

**Use rule for all G-1…G-9:** downstream phases may cite a gap ID as a requirement input; they may not cite it as an available feature. Closing any gap requires an A03 contract change + pause-guard review under the settled rulings, per strict-additive (§0.4).

## 5. Unknown list (normative — every unfound artifact marked unknown)

Inherited from T1 §8 (U1–U12 apply unchanged; the FSM module, workflowz module, `transition.md`, skill bodies, query implementations, pstack sources, Ultrathink/workflowz existence, and current-tree truth remain unknown). Additional N3-specific unknowns:

| # | Item | Why unknown |
|---|---|---|
| N-U1 | `TaskNode` fields, `plan_graph` / `topological_waves` signatures and bodies | `swarm/graph_planner.py` not in target reads; T3 names exports only |
| N-U2 | `CycleError` payload, throw site, catch/handler | Named export only; no source or handler in T1–T3 |
| N-U3 | `tests/test_graph_reuse.py` pins (cycle, waves, replay, fan-out bound) | Oracle reference only; body not read |
| N-U4 | `contracts/sc-graph-engine.json` (AC-39…AC-48), `contracts/sc-enterprise.json` (AC-77…AC-78) entity fields | Data-contract references only; bodies not read |
| N-U5 | `docs/omp-reuse.md` §2 guidance; `web/src/*.mjs` renderers; web component tests | References/renderers outside the three reads; T3 assigns them to other slices |
| N-U6 | Wave→parallel execution mapping, fan-in join, failure→successor invalidation, retry scope, memo keys | No export, field, or paragraph in T1–T3 states any of them |
| N-U7 | `graph.start_node` selection rule; multi-parent / diamond-DAG handling; empty/singleton graph behavior | No construction semantics in scope |
| N-U8 | Performance budgets, scale limits, ordering determinism | Absent from T1–T3; any hot-path claim would be invention |
| N-U9 | Current-tree truth of any T2/T3 claim (phase statuses, contract freshness, core behavior) | Read-only audit; nothing re-verified, no commands run |

## 6. Verification checks performed (this audit)

- [x] Three target files read in full (T1 all 137 lines; T2 phases 6–15 + 14.1–14.7 headers/statuses; T3 all 73 lines).
- [x] Model §1: every field, export, and screen cites its exact T3/T1/T2 string; reconstructions labeled working-assumption/unknown.
- [x] Ops §2: every established cell cites T1–T3; every unknown cell says unknown with a reason.
- [x] Absent catalog §4 (G-1…G-9): each gap states the evidence of absence; none presented as a default.
- [x] Settled rulings §0 restated without relitigation; no new pause kind; no authority drift (graph = what-order/what-runs only).
- [x] No implementation, no code edit, no tracker write, no gate/formatter/test invocation (per assignment contract). Only file written: this doc.

## 7. Counts & deliverable

- Node types: **5 rows** (§1.1). Edge types: **4 rows** (§1.2).
- Ops assessed: **8** (traversal, critical-path, fan-out/fan-in, partial-failure, subgraph retry, memoization, ordering, dynamic behavior).
- Absent capabilities: **9** (G-1…G-9), all gaps not defaults.
- N3 unknowns: **9** (N-U1…N-U9) atop inherited T1 U1–U12.
- Path: `docs/design/audit-n3-SPE42105.md` (new file; only file written).
