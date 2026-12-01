# Audit N6 — FSM-compatible graph upgrades, ranked (SPE-42109)

Ref: https://linear.app/swcstudio/issue/SPE-42109/n6-rank-fsm-compatible-graph-upgrades
Date: 2026-12-01 · Wave 3 · read-only audit (no implementation, no tracker writes, no gates/formatters/tests)
Scope: exactly the four target reads; every claim cites one of them; anything else is `unknown`.
Contract: no code edits; this new doc is the only file written (file-disjoint with sibling Wave-3 lanes).

Target reads:

- `T1` = `docs/design/audit-n2-SPE42107.md` (FSM strictness + persistence: S1–S17, E1–E22, T-INIT-1…T-BLK-4, F-1…F-12, C-1…C-6, D-M1…D-M5, V1–V10)
- `T2` = `docs/design/audit-n3-SPE42105.md` (graph model + ops: node/edge types, `plan_graph`/`topological_waves`/`CycleError`, ops table, G-1…G-9, N-U1…N-U9)
- `T3` = `docs/design/audit-n4-SPE42108.md` (lifecycle failure + gap trace: S1–S20, F1–F12, controls, G1–G8)
- `T4` = `docs/design/audit-n5-SPE42106.md` (unknowns blocking implementation: clusters A–D, gates D-*/E-*, return paths `R-EVIDENCE`/`R-USER`/`R-SCOPE`)

Sibling kinship: N6 does not re-decide N1–N5. It ranks upgrade candidates that fit inside
their settlement. A candidate that needs a new pause kind, a second transition authority,
a liveness-over-correctness shortcut, or a non-additive change is marked BLOCKED and returns
via §8 before any design begins.

## 0. Settled rulings (do not relitigate — inherited from T1 §0 / T2 §0 / T3 §0 / T4 §0)

1. **Reliability-first (q1).** Ambiguity resolves toward fail-closed pauses and explicit user decisions (T1 PG-1…PG-9; T3 PG-1…PG-9; T4 §5 precedence).
2. **FSM sole authority (q2).** One executor owns transition semantics (advance/pause/retry/skip). Graph answers only **what-order / what-runs**; never advances state (T2 §3; T1 §1b host-vs-FSM split).
3. **Strict additive (q3).** This doc is a ranking overlay only. It changes no workflow step, no ROADMAP phase, no STATE field, no contract, no gate.
4. **Pauses fixed (q4).** The pause set is closed (PG-1…PG-9). Every human ask below routes through an existing PG guard; no new pause kind is introduced by N6.

Enforcement: each candidate carries an explicit `FSM interaction` line judged against q2/q4.
Any candidate with FSM-compatibility ≤ 2 is ranked last in its group and marked
`BLOCKED needs=human-approval` pending an `R-USER` ruling — it is not implementable as drawn.

## 1. Scoring rubric (all dimensions 1–5, higher = more desirable)

| Axis | Short | 5 means | 1 means |
|---|---|---|---|
| Evidence strength | EV | verified gap cited in ≥2 audits with exact hook | pure speculation, no hook |
| FSM compatibility | FS | pure advisory projection, no authority move, no new pause | moves transition authority or needs new pause |
| Graph benefit | GB | closes a load-bearing gap (validation, scheduling, recovery) | cosmetic / speculative optimizer |
| Implementation risk | IR | docs/schema-only, low risk | new runtime, new protocol, joint-bound unknowns |
| Backward compatibility | BC | additive, N-1 readers unaffected | breaks contract, rewrites history, changes edge grammar |
| Operational cost | OC | negligible (append-only line, grep-able row) | new daemon, per-wave telemetry store, cache invalidation |
| Reversibility | RV | delete the projection, resume legacy loop | irreversible migration, digest-keyed cache, rewritten history |

`Total` = unweighted sum (max 35). Ranking is by `Total` within each group; ties break
on `FS` then `EV` (q2 then evidence first, per q1). Scores are audit judgments on the
evidence of T1–T4, not measured estimates. `IR`/`OC` are inverted (5 = low risk/cheap)
so that a higher total always means "safer and more valuable first".

Mark: `[VERIFIED-GAP]` = absence proven by T1–T4 with a gap ID; `[HYPOTHESIS]` = proposal
whose mechanism or semantics are `unknown` in T1–T4 and must pass a T4 gate before design.

## 2. FSM hardening (ranked)

### H1 — Persist `RETRY_COUNT` to STATE (durable ceiling) [VERIFIED-GAP] — EV5 FS5 GB3 IR4 BC5 OC5 RV5 = 32
- Gap: T1 F-10/D-M1/C-4 (memory-only counter, fails open on crash); T3 G8/F8 (crash resets ceiling, 3 fresh retries per resume).
- Precondition: T4 E-C1/E-C2 answered or scoped out (FSM prose accepted as authority); single-writer serial append assumed (T4 D-D1).
- FSM interaction: none beyond durability — ceiling value, PG-9 halt, and `## Needs Human` row semantics unchanged; still routes via existing PG-9.
- Graph operation affected: none (retry accounting only; wave/ready order untouched).
- Failure mode: torn/dup counter row on crash → mitigation: append-only `retry <phase>/<step> <n>` lines, reader takes max; artifacts-decide on disagreement (T1 §7 C-4 question becomes a spec row).
- Rollback/compat impact: additive STATE line; old readers ignore it (BC5); delete lines to revert (RV5). No contract bump.

### H2 — Replay-safe §4d / `summaryLine` dedup key (`runId` + phase) [VERIFIED-GAP] — EV4 FS5 GB3 IR4 BC5 OC5 RV5 = 31
- Gap: T1 V6/C-1 (no dedup rule; safety argued via §4b ordering only); T3 G4 (no torn-write detector).
- Precondition: `runId = makeRunId(milestoneId, sessionAnchor)` stable across resume (T1 §1b; anchor source `unknown` per T1 V2 → carry as T4 E-C4 question, default to "same-CLI resume only").
- FSM interaction: read-only guard in §4b/§4d (skip duplicate append when key present); no transition change, no new pause.
- Graph operation affected: traversal/projection only — dispatch provenance (`summaryLine`) becomes idempotent under re-dispatch.
- Failure mode: key collision across CLIs mints same runId → duplicate suppressed wrongly; fails closed by bounding to §4b reconcile (`MAX_RESTARTS=1`, T1 §7 C-6) and documenting the bound.
- Rollback/compat impact: additive key columns; legacy grep still matches (BC5); drop the key check to revert (RV5).

### H3 — Disambiguate three `blocked` senses (gate vs dispatch vs stop-failure) [VERIFIED-GAP] — EV4 FS5 GB2 IR5 BC5 OC5 RV5 = 31
- Gap: T1 F-7 (same word = resume-and-retry input per §4b and required pause output per T-GATE-2).
- Precondition: none (docs-only vocabulary fix; no evidence gate).
- FSM interaction: rename only in prose/records (`pstack.blocked` / `dispatch.blocked` / `stop.blocked`); §4b matches only `pstack.*`; HANDLE_BLOCKER text unchanged; no guard change.
- Graph operation affected: none.
- Failure mode: old STATE lines with bare `blocked` → reader rule: treat as `pstack.blocked` (re-resolve via §4c, T1 T-GATE-1) — safe direction is retry, never silent advance.
- Rollback/compat impact: additive qualifier; bare-word readers keep legacy interpretation (BC5); revert by dropping qualifier (RV5).

### H4 — Name the interactive-overlap barrier token (completion + routing proof) [VERIFIED-GAP] — EV4 FS4 GB4 IR3 BC4 OC4 RV4 = 27
- Gap: T1 F-5/C-5/D-M2 (prose barrier, no predicate: which agent, what completion token, what happens on loss); T3 S14/F5 (overlap permitted only on Codex, `#1708` nesting rule).
- Precondition: T4 E-C3 (skill/agent handle semantics for background plan/execute) for the path that uses overlap; sequential runtimes excluded by construction.
- FSM interaction: barrier stays an FSM guard before plan(N+1) (existing edge T-IT-1); token is evidence the guard checks, not a new authority; loss routes to HANDLE_BLOCKER (existing PG-2), never around it.
- Graph operation affected: wave/overlap eligibility — declares which (N, N+1) pair may overlap; graph proposes, FSM disposes (T2 §3).
- Failure mode: half-written PLAN from killed agent reads as `has_plans=true` → mitigation: barrier requires SUMMARY-verified routing(N) complete, not PLAN presence alone (T1 V4 carried as open question until E-C3 passes).
- Rollback/compat impact: additive token field on dispatch record; sequential readers ignore (BC4); disable overlap flag to revert (RV4). Needs T4 `R-EVIDENCE` before design.

## 3. Graph expressiveness (ranked)

### E1 — DAG validation contract (orphan / dangling / self-loop / duplicate / empty / missing `start_node`) [VERIFIED-GAP] — EV5 FS5 GB5 IR4 BC5 OC4 RV5 = 33
- Gap: T2 G-1 (no validate/lint export; only `plan_graph`/`topological_waves`/`CycleError` exist).
- Precondition: T4 E-C5 (schema: fields, edge grammar, insertion writer) answered at least as "ROADMAP markdown is the schema" or with a cited schema.
- FSM interaction: validation runs as a pre-DISCOVER advisory lint; violations route to HANDLE_BLOCKER via existing PG-2 (like malformed artifacts, T3 F3); graph never blocks advancement itself (q2).
- Graph operation affected: DAG construction (`plan_graph` inputs) + traversal preconditions.
- Failure mode: over-strict lint rejects the live linear ROADMAP (6→…→15 + 14.1–14.7) → mitigation: validate warns-first; `empty`/`duplicate-id` are the only hard fails in v1; rest advisory until pinned by oracle tests (cf. T2 N-U3).
- Rollback/compat impact: additive lint screen/field; no edge-grammar change (BC5); remove lint to revert (RV5). Top rank overall.

### E2 — Conditional / predicate edges [HYPOTHESIS] — EV2 FS2 GB4 IR1 BC1 OC2 RV2 = 12 ⛔ BLOCKED
- Gap: absence verified (T2 G-2: sole vocabulary is predecessors / `Depends on`; ROADMAP linear, T1 §5.2) but semantics entirely `unknown`.
- Precondition: T4 D-A1 (what `workflowz` names) + E-C5 (edge grammar) + `R-USER` accepting a contract change (new edge type + FSM routing rule).
- FSM interaction: VIOLATES q2/q4 as drawn — needs a new branch predicate evaluator and a routing rule (which branch advances, who asks on ambiguous predicate). No existing PG covers predicate-false vs predicate-error.
- Graph operation affected: edge type + DAG construction + traversal (branch selection).
- Failure mode: predicate evaluated by graph advances state without FSM guard → silent progress (q1 violation). Must route every branch through ROUTE/HANDLE_BLOCKER.
- Rollback/compat impact: breaking contract change (new edge fields; old renderers misread predecessors) → major bump + migration + consumer ack required; autonomy L3. Ranked last; do not design before `R-USER` + `R-SCOPE`.

### E3 — Priority / weight / deadline fields + priority dispatch [HYPOTHESIS] — EV2 FS3 GB3 IR2 BC2 OC3 RV3 = 15 ⛔ DEFER
- Gap: absence verified (T2 G-4: no priority field, no scheduler export; overlap is flag-gated, T1 D3) but policy `unknown`.
- Precondition: T4 D-D4 (envelope: which thresholds bind) + decision on wave-vs-priority precedence.
- FSM interaction: priority may only reorder the eligible queue inside ITERATE (existing T-IT-1 edge); must not bypass PG-2/PG-8/PG-9 or deferred-map exclusion.
- Graph operation affected: ordering guarantee (`ready_position` tie-break) + scheduling policy.
- Failure mode: priority starves a blocked/deferred phase or reorders past a `verification_deferred_*` halt → mitigation: deferred/blocked exclusion applied before priority sort (existing filter first, T1 §7 D-M4).
- Rollback/compat impact: new optional fields (BC2 — readers that sort numerically break ties differently); revert by ignoring fields (RV3). Defer until E1 + S1 land.

## 4. Scheduling / parallelism (ranked)

### S1 — Formalize wave-eligibility as advisory projection (same wave = may-run-together) [HYPOTHESIS] — EV3 FS5 GB4 IR4 BC5 OC5 RV5 = 31
- Gap: working assumption only (T2 §1.6: follows from `topological_waves` name + `ready_position`; T2 marks it unknown, not a contract promise).
- Precondition: T4 E-C5 + N-U1 (`topological_waves` signature/body) scoped: v1 pins only the projection fields (`ready_position` per node), not the algorithm.
- FSM interaction: waves are eligibility hints into DISPATCH → EXECUTE; every unit still traverses FSM guards (T2 §3; T1 D5–D7); `fallback: blocked` still halts (T3 F10/PG-7).
- Graph operation affected: topological order projection + parallel-vs-sequential scheduling input.
- Failure mode: reader treats wave as execution order and fans out without FSM → mitigation: contract stamps `advisory: waves do not advance state` (q2) + renderer-never-recomputes rule (T2 single-writer core).
- Rollback/compat impact: additive documentation/field annotation; no behavior change in sequential default (BC5); remove annotation to revert (RV5).

### S3 — Per-skill wall-clock timeout + retry backoff schedule [VERIFIED-GAP] — EV4 FS5 GB3 IR3 BC5 OC3 RV4 = 27
- Gap: T3 G3 (no per-skill timeout; `RETRY_COUNT` bounds attempts, not elapsed time; host constants cover pstack only); T3 §4 controls table.
- Precondition: T4 D-D4 (which envelope items bind + verbatim values); skills on path per T4 E-C3.
- FSM interaction: timeout fires as a skill-failure input to existing edges (T3 F6 → HANDLE_BLOCKER PG-2; advisory hooks stay non-blocking per T1 F-4); no new pause; backoff delays are waits, not states.
- Graph operation affected: scheduling policy (elapsed-time bound per node execution).
- Failure mode: too-short timeout kills slow-but-healthy execute → mitigation: timeouts start permissive + logged, enforce only after T4 D-D4 ruling; hung-skill escalation always pauses (q1), never kills-and-continues.
- Rollback/compat impact: additive timeout columns; unset = legacy unbounded (BC5); clear values to revert (RV4). OC3 (tuning cost).

### S2 — Bounded fan-out value + fan-in join semantics (barrier/quorum/first-wins) [VERIFIED-GAP] — EV3 FS4 GB4 IR3 BC4 OC3 RV4 = 25
- Gap: T2 ops table (bound pinned only by unread oracle `tests/test_graph_reuse.py`; value, enforcement point, fan-in join all `unknown`); T2 N-U3/N-U6.
- Precondition: T4 `R-EVIDENCE` (read the oracle test body) then `R-USER` to choose join semantics.
- FSM interaction: fan-in join is an FSM barrier (like H4): join predicate must hold before ROUTE; partial failure routes per-wave to HANDLE_BLOCKER (PG-2), never graph self-repair (T2 §1.7 posture).
- Graph operation affected: fan-out/fan-in + partial-failure propagation (successor invalidation rule still `unknown` until ruled).
- Failure mode: first-wins join masks sibling failures → mitigation: default barrier (all-units-routed) per q1; quorum/first-wins only with explicit `R-USER` + deferred-row accounting.
- Rollback/compat impact: additive bound/join fields; default bound = current sequential behavior (BC4); restore default to revert (RV4).

### S4 — Max parallelism / worker pool / backpressure policy [HYPOTHESIS] — EV2 FS3 GB3 IR2 BC3 OC2 RV3 = 16 ⛔ DEFER
- Gap: entirely `unknown` (T2 §1.6: max parallelism, pool, backpressure absent from T1–T3).
- Precondition: S1 + S2 + S3 landed first; T4 D-D1 (writer/pool ownership) + D-D4 (envelope) ruled.
- FSM interaction: pool pressure must surface as HANDLE_BLOCKER inputs (PG-2), never as graph-side queue drops; no silent shedding.
- Graph operation affected: scheduling policy + dynamic behavior under load.
- Failure mode: backpressure drops a phase without a deferred/blocked row → lost work; mitigation: every shed unit gets a STATE row + resume command (existing PG-8/PG-9 rows).
- Rollback/compat impact: new runtime surface (BC3); revert to sequential default (RV3). OC2 (pool ops cost). Defer to a later milestone.

## 5. Observability (ranked)

### O1 — Graph execution telemetry (per-wave timing, queue depth, stall detection) [VERIFIED-GAP] — EV4 FS5 GB4 IR3 BC5 OC3 RV5 = 29
- Gap: T2 G-5 (only render-only screens + prose projections; no metrics/spans/timings/wave logs); T3 §4 (log volume/retention `unknown`).
- Precondition: none for file-append telemetry; store-backed telemetry needs T4 D-D1 (writer) + D-D3 (read list).
- FSM interaction: telemetry is a projection written after transitions (like STATE appends); never gates advancement; stall detector emits a PG-2 blocker ask, never auto-skips (q1).
- Graph operation affected: observability of traversal/waves/ordering (not traversal itself).
- Failure mode: telemetry write fails or lags → run continues (telemetry is advisory, T1 F-4 pattern); stall false-positive → mitigation: detector threshold from T4 D-D4, fires an ask, not an action.
- Rollback/compat impact: additive log lines/screens (BC5); stop emitting to revert (RV5). OC3 (volume/retention tuning).

### O2 — Sequenced STATE appends + torn-line detector [VERIFIED-GAP] — EV3 FS5 GB2 IR3 BC5 OC4 RV5 = 27
- Gap: T3 G4 (append-only discipline + re-read recovery, no lock/seq/torn detector); T1 §6 atomicity notes.
- Precondition: single-writer assumption (T4 D-D1) held; sequence scope = one milestone run.
- FSM interaction: sequence numbers are integrity evidence for existing re-entry (T1 §7 re-entry table); no guard change.
- Graph operation affected: none directly (persistence integrity under concurrent appends, T3 F5).
- Failure mode: seq gap on legacy lines (pre-sequence) → reader rule: unsequenced lines sort before sequenced ones, gaps warn (never halt a healthy run).
- Rollback/compat impact: additive `seq=` prefix; legacy grep unaffected (BC5); strip prefix to revert (RV5).

### O3 — Log retention / rotation + redaction audit [HYPOTHESIS] — EV2 FS5 GB2 IR4 BC5 OC4 RV5 = 27
- Gap: T3 §4 (retention `unknown`); redaction stated (`redactSecrets`/`redactReason`, T3 S18/F9) but registry/bodies `unknown` (T1 V2).
- Precondition: T4 `R-EVIDENCE` on redaction call sites for the path; retention values via T4 D-D4.
- FSM interaction: none (post-write hygiene); redaction failures route to PG-2 ask, never silent persist of secret-shaped text (T2 NFR-S3 posture).
- Graph operation affected: none (projection hygiene).
- Failure mode: aggressive rotation deletes evidence a resume needs (artifacts-decide breaks) → mitigation: rotation covers telemetry only, never CONTEXT/PLAN/SUMMARY/STATE (T1 §6 evidence files pinned).
- Rollback/compat impact: additive policy doc + rotation config; evidence files untouched (BC5); disable rotation to revert (RV5).

## 6. Recovery / idempotency (ranked)

### R3 — Close the `transition.md` fan-out crash window (order + winner rule) [VERIFIED-GAP] — EV4 FS4 GB3 IR2 BC4 OC4 RV3 = 24
- Gap: T1 C-2/V1 (STATE+ROADMAP fan-out order unstated; body unread N1 U3); T3 §3 atomicity verdict (multi-file transitions NOT atomic).
- Precondition: T4 E-C2 (quote `transition.md` routing table verbatim) — no design before the body is read.
- FSM interaction: documents the existing `passed → transition.md → iterate` edge (T1 T-RTE-1); on mid-write crash, artifacts-decide + rewrite projections (T3 §3), never re-fire the transition blindly.
- Graph operation affected: DAG进度 projection (ROADMAP progress fields) write order.
- Failure mode: STATE updated but ROADMAP not (or reverse) → reader rule: SUMMARY+VERIFICATION win; projections rewritten on next iterate (T3 §3 crash-window rule).
- Rollback/compat impact: doc-only ordering statement + idempotent rewrite procedure (BC4); revert to current unstated order (RV3). IR2 (touches the hottest path — review bar highest).

### R4 — Harden run-id mint + reconcile (anchor source, liveness probe, duplicate-CLI bound) [VERIFIED-GAP] — EV3 FS4 GB3 IR3 BC4 OC4 RV4 = 25
- Gap: T1 C-6/V2 (anchor source, probe mechanism `unknown`; `MAX_*` bounds only guard); T3 F9 (reconcile before start).
- Precondition: T4 E-C4 (`makeRunId`, liveness probe, `redactSecrets` internals) via `R-EVIDENCE`.
- FSM interaction: reconcile stays an FSM pre-gate (§4b); same-run-id → no-op/bounded restart, different → new run (T1 §7 re-entry); no change to the rule, only to its inputs' provenance.
- Graph operation affected: none (host lifecycle lane).
- Failure mode: two resumed CLIs mint same runId → both claim live handle → mitigation: document the bound (same-host only until anchor proven unique) + `MAX_RESTARTS=1` retained (q1).
- Rollback/compat impact: additive anchor/probe documentation + bounds restated (BC4); keep prior bounds to revert (RV4).

### R1 — Subgraph-scoped retry (re-run failed wave/sub-DAG, not whole graph) [HYPOTHESIS] — EV3 FS3 GB5 IR2 BC3 OC3 RV3 = 22 ⛔ DEFER
- Gap: T2 ops table (only FSM-level retries exist: gap-closure ≤1 + fix-and-retry ceiling 3, T1 PG-9; no retry API in exports).
- Precondition: H1 + H2 + S2 landed; T4 E-C1/E-C3 (retry scope vs FSM ceiling interaction) + `R-USER` on joint bound (closure → blocker-retry nesting, T1 F-8).
- FSM interaction: subgraph retry is an FSM loop through existing PLAN→DISPATCH→EXECUTE→ROUTE with the deferred/skip map excluding unaffected nodes; each re-entry still asks per PG-2/PG-4 (no silent re-run).
- Graph operation affected: subgraph retry + partial-failure propagation (successor invalidation rule must be pinned first).
- Failure mode: nested ceilings spin (closure → blocker-retry → closure, T1 F-8) → mitigation: joint counter (total attempts per phase across both ceilings) + hard stop at `needs_human` (PG-9).
- Rollback/compat impact: new retry operator surface (BC3); `--from N` queue resume remains the fallback (RV3). Defer: GB5 but IR2/FS3 — needs the hardening lane first.

### R2 — Graph-level replay operator (re-walk waves to a prior `ready_position`) [HYPOTHESIS] — EV2 FS3 GB4 IR2 BC3 OC3 RV3 = 21 ⛔ DEFER
- Gap: T2 G-7 (idempotent replay pinned only by unread oracle; `--from N` queue resume is not graph replay).
- Precondition: R1 scoped + T4 `R-EVIDENCE` (oracle test body) + determinism statement (tie-break rule, T2 N-U8 `unknown` until ruled).
- FSM interaction: replay is operator-invoked re-derivation through FSM guards (like `--from N`), never a graph-side state rewrite; replayed transitions re-verify (`verification.status` re-read, T1 §7 D-M5).
- Graph operation affected: replay + ordering guarantee (determinism under ties required).
- Failure mode: non-deterministic re-walk reaches a different wave → mitigation: replay without a pinned tie-break is refused (fail-closed, q1); record refusal + `R-USER`.
- Rollback/compat impact: new operator (BC3); `--from N` remains (RV3). Defer behind R1.

## 7. Validation gates (ranked)

### V1 — `CycleError` payload + handler contract → PG-2 routing [VERIFIED-GAP] — EV4 FS5 GB4 IR3 BC5 OC4 RV4 = 29
- Gap: T2 §1.7 (algorithm, payload, throw site `unknown`; posture fail-closed; recovery `unknown`); T4 E-C5/B2.
- Precondition: T4 `R-EVIDENCE` (payload + throw site + catch site) — handler text quoted, not paraphrased.
- FSM interaction: cycle surfaces as blocker (PG-2) through FSM (T2 §1.7 posture); graph never self-repairs (no remediate edge); retry/skip/stop are the only exits (q4).
- Graph operation affected: cycle detection + DAG construction precondition.
- Failure mode: cycle reported without the offending edge set → unactionable blocker (T3 G1 pattern) → mitigation: payload must carry cycle path (nodes + edges) or the handler refuses to close the ask as actionable.
- Rollback/compat impact: additive payload fields + handler branch (BC5); unknown-screen-throws posture retained (RV4).

### V3 — Machine-readable terminal contract (exit code / result JSON alongside banners) [VERIFIED-GAP] — EV3 FS5 GB2 IR4 BC5 OC5 RV5 = 28
- Gap: T3 G7 (banners sole return signal; exit-code contract `unknown`).
- Precondition: none (additive projection; banner text frozen).
- FSM interaction: none — contract reflects terminal state after TEARDOWN/STOPPED/`needs_human` (T1 §3 terminals; T3 §6 return path); never adds a terminal.
- Graph operation affected: none.
- Failure mode: wrapper parses new contract while old runs emit banners only → mitigation: banners remain canonical until contract v1 pinned; contract carries `banner_prefix` echo for cross-check.
- Rollback/compat impact: purely additive artifact (BC5/RV5/OC5). Safe early win; ranked above V2 on reversibility.

### V2 — `--pick next_action` vocabulary grammar (open-ended status routing) [VERIFIED-GAP] — EV4 FS4 GB3 IR3 BC4 OC5 RV4 = 27
- Gap: T1 V5 (value set outside reads, #5118); T3 G1 (empty `next_action` → empty blocker description, still pauses).
- Precondition: T4 `R-EVIDENCE` (enumerate the value set from the owner) or rule "closed set + free-text with prefix".
- FSM interaction: ROUTE on other-status stays via HANDLE_BLOCKER (existing T-RTE-6/PG-2); grammar only makes the ask actionable; empty value → explicit "owner gave no action" blocker text (still pauses, q1).
- Graph operation affected: none (routing input hygiene).
- Failure mode: owner invents a value the grammar rejects → fail-closed: route to blocker with the raw value quoted (never coerce to a status word, T3 F1 discipline).
- Rollback/compat impact: additive grammar doc + empty-value branch (BC4); drop grammar to revert (RV4).

### V4 — Skip-marker schema (so skipped phases stay skipped) [VERIFIED-GAP] — EV3 FS4 GB3 IR4 BC4 OC5 RV4 = 26
- Gap: T3 G2 (skip path vs re-filter `phase_complete !== true` kept; marker write `unknown`, T4 E-C3).
- Precondition: T4 E-C3 (which skill sets the flag) via `R-EVIDENCE`.
- FSM interaction: skip stays HANDLE_BLOCKER → ITERATE (existing T-BLK-2/PG-2); marker is the durable proof the re-filter excludes (like deferred map, T1 §7 D-M4).
- Graph operation affected: queue filter input (discover/iterate exclusion set).
- Failure mode: marker missing → phase re-enters queue (silent un-skip) → mitigation: iterate warns on skip-without-marker (fail-closed list, q1) until schema pinned.
- Rollback/compat impact: additive marker field/row; absent marker = legacy behavior (BC4); remove marker writes to revert (RV4).

## 8. Extensibility (ranked — all deferred by default)

### X2 — Artifact lineage (derivation edges + input digests, beyond correlation chain) [HYPOTHESIS] — EV2 FS4 GB3 IR2 BC4 OC2 RV3 = 18 ⛔ DEFER
- Gap: T2 G-6 (correlation-id chain is linkage, not lineage; per-node files are FSM persistence, T1 §6).
- Precondition: O1 + V4 landed (telemetry + durable markers first); T4 E-C3/D-D3 (which artifacts count + closed read list).
- FSM interaction: lineage is a projection over existing evidence (CONTEXT→PLAN→SUMMARY); never gates ROUTE; verification still reads `verification.status`, not digests (q2).
- Graph operation affected: lineage (new edge class, explicitly not `predecessor_links` — do not conflate, T2 G-6 use rule).
- Failure mode: digest mismatch blocks a healthy phase → mitigation: mismatches warn + route to PG-2 ask, never auto-fail (q1); digests advisory until invalidation policy is ruled.
- Rollback/compat impact: additive sidecar (BC4); drop sidecar to revert (RV3). OC2 (digest propagation cost).

### X3 — Critical-path / earliest-start / slack optimizer [HYPOTHESIS] — EV2 FS4 GB2 IR2 BC4 OC2 RV4 = 18 ⛔ DEFER
- Gap: T2 G-8 (no longest-path export/field; wave order ≠ critical-path priority).
- Precondition: S1 pinned (wave semantics) + determinism ruled; optimizer advisory-only charter.
- FSM interaction: optimizer output is a display rank inside ITERATE; dispatch order changes only within the eligible set and still ask on blockers (q2/q4 intact).
- Graph operation affected: scheduling policy (optimizer over DAG, not a new edge type).
- Failure mode: optimizer reorders past a deferred halt → guarded by deferred-exclusion-first (same mitigation as E3).
- Rollback/compat impact: additive rank column (BC4); ignore column to revert (RV4). GB2 (linear ROADMAP gains little).

### X4 — Incremental / dynamic expansion API (insert nodes mid-run) [HYPOTHESIS] — EV3 FS2 GB4 IR1 BC2 OC2 RV2 = 14 ⛔ BLOCKED
- Gap: T2 G-3 (ROADMAP re-read catches inserts, T1 §5.4, but no incremental `plan_graph` API; conflating the two forbidden).
- Precondition: T4 D-A1 + E-C5 + B3 (insertion writer + rewrite procedure) + `R-USER` reconciling with "run never adds phases" (T3 §3 non-goal / T4 R-SCOPE note).
- FSM interaction: BLOCKED as drawn — mid-run insertion into an executing wave plan bypasses DISCOVER filtering unless re-derived through ITERATE re-filter + PG-2 ask on provenance failure (T1 F-1 unnamed-writer risk).
- Graph operation affected: DAG construction (incremental) + dynamic behavior.
- Failure mode: external writer mutates queue mid-run with no provenance → mitigation: insertion requires named writer + guard check at next iterate; unprovenanced nodes quarantine to blocker (q1).
- Rollback/compat impact: new API surface + edge lifecycle (BC2); rollback = whole-graph re-plan fallback (RV2). Needs `R-USER` + `R-SCOPE` before any design.

### X1 — Memoization / result caching (cross-run node reuse) [HYPOTHESIS] — EV2 FS2 GB4 IR1 BC2 OC2 RV2 = 13 ⛔ BLOCKED
- Gap: T2 G-9 (no cache export/key/invalidation; new contract surface with FSM verification implications).
- Precondition: X2 (lineage/digests) + R2 (determinism) + T4 D-D4/B3 (invalidation + rewrite procedure) — longest chain in this audit.
- FSM interaction: BLOCKED as drawn — cache-hit must still traverse ROUTE verification (`verification.status` re-read); a hit that skips verification is a second transition authority (q2 violation).
- Graph operation affected: memoization + ordering (hit fast-path).
- Failure mode: stale hit replays `passed` without evidence → mitigation: hits are advisory proposals; FSM re-verifies artifacts-decide (T3 §3) and any digest doubt routes to PG-2/PG-4 ask (q1).
- Rollback/compat impact: new key/invalidation surface, cache store ops (BC2/OC2); rollback = cache-bypass flag, but poisoned entries need a purge plan (RV2). Lowest rank; last resort.

## 9. Cross-group priority (build order under q1–q4)

- **P0 — land first (safe, additive, high-total):** E1 (33) → H1 (32) → H2/H3 + S1 (31) → O1/V1 (29) → V3 (28).
  Rationale: validation + durable ceilings + replay-safety + advisory wave semantics + telemetry/handler payload + machine terminal. Each is additive, needs no new pause, and unblocks a T4 gate chain.
- **P1 — land next (needs one bounded `R-EVIDENCE`):** H4, S3, O2, O3, V2, V4, R4 (24–27).
  Rationale: barrier token, timeouts, sequenced appends, retention, grammar, skip-marker, run-id provenance. One file/command each (T4 `R-EVIDENCE` scope); `R-USER` only if the body is absent.
- **P2 — design after P0/P1 (needs joint-bound or determinism rulings):** R3 (24) → S2 (25) → R1/R2 (21–22, deferred).
  Rationale: transition fan-out order, fan-in join, subgraph retry, replay operator. Each touches the hot path (ROUTE/ITERATE) and inherits the T1 F-8 nesting risk — joint counters + determinism first.
- **Defer — do not design in this train:** E3 (15) → S4 (16) → X2/X3 (18) → E2/X4/X1 (12–14, BLOCKED).
  Rationale: priority/pool/lineage/optimizer add policy without a proven load problem on the observed linear graph; conditional edges, dynamic expansion, and memoization each need a breaking contract change and/or a second authority — L3 by the autonomy ceiling, out of scope until `R-USER` + `R-SCOPE` rule otherwise.

Settled-ruling check on the ordering: no P0/P1 item moves transition authority (q2),
adds a pause (q4), rewrites a step/phase/field (q3), or prefers liveness over an ask (q1).
Every BLOCKED/DEFER item names the exact gate that must pass first (§8).

## 10. Verification performed (this audit)

- [x] Four target files read in full (T1 §§0–9 + counts; T2 §§0–7; T3 §§0–9 incl. truncated-line tails via raw ranges; T4 §§0–7).
- [x] Every candidate cites ≥1 gap/hook ID from T1–T4 (F-*, C-*, D-M*, V*, G-*, N-U*, U*, PG-*, D-*/E-*/R-*); reconstructions labeled `[HYPOTHESIS]`, absences labeled `[VERIFIED-GAP]`.
- [x] Every candidate states precondition, FSM interaction, graph operation affected, failure mode, and rollback/compat impact; every group is internally ranked by scored total with FS-then-EV tie-break.
- [x] Settled rulings §0 restated without relitigation; no new pause kind; graph = what-order/what-runs only throughout.
- [x] No implementation, no code edit, no tracker write, no gate/formatter/test invocation. Only file written: this doc.

## 11. Unknown list (normative — carried, not resolved)

Inherited: T1 V1–V10 (transition atomicity, run-id anchor/probe, commit rules, barrier token, `next_action` grammar, dedup, `section_manifest`/converge, hook registry, number-grammar edges, deferred append-vs-update) · T2 N-U1…N-U9 (`TaskNode`/`plan_graph`/`topological_waves`/`CycleError` bodies, oracle test pins, engine/enterprise entity fields, renderer guidance, wave→parallel mapping, `start_node` rule, budgets/determinism, tree truth) · T3 U1–U10 (FSM module, workflowz module, `transition.md`, templates/steps, query/playbook impls, pstack sources, skill bodies, atomicity/timeouts/exit-code, tree truth, out-of-scope facts) · T4 clusters A–D gates (D-A1/A2/B3/D1/D4 decisions; E-A3/B1/B2/C1–C6/D2/D3/D5 evidence).
N6 adds no new unknown beyond the `[HYPOTHESIS]` marks above; each hypothesis names the T4 gate that would resolve it.

## 12. Counts & deliverable

- Candidates: **26** (FSM hardening 4; expressiveness 3; scheduling 4; observability 3; recovery 4; validation 4; extensibility 4; ranked within groups as §2–§8).
- Score range: **33 (E1) → 12 (E2)**; P0 threshold ≥28; P1 24–27; P2 21–25 with prerequisites; Defer ≤18 or FS≤2.
- Marks: **[VERIFIED-GAP] 15** (H1–H4, E1, S2–S3, O1–O2, R3–R4, V1–V4) · **[HYPOTHESIS] 11** (E2–E3, S1, S4, O3, R1–R2, X1–X4); of which **BLOCKED 3** (E2, X4, X1) and **DEFER 6** (E3, S4, R1–R2, X2–X3).
- Settled rulings enforced: **4** (q1 reliability-first, q2 FSM sole authority, q3 strict additive, q4 pauses fixed).
- Return paths: `R-EVIDENCE` (one file/command per gate) → `R-USER` (existing PG-1…PG-9 ask) → `R-SCOPE` (A01/owner rescope); precedence per T4 §5.
- Path: `docs/design/audit-n6-SPE42109.md` (new file; only file written).
