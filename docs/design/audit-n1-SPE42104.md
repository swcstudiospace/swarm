# Audit N1 — FSM–graph division of labor (SPE-42104)

Ref: https://linear.app/swcstudio/issue/SPE-42104/n1-clarify-fsm-graph-division-of-labor
Date: 2026-12-01 · Wave n1 · read-only audit (no implementation, no tracker writes)
Scope: exactly the four target reads; every claim cites one of them; anything else is `unknown`.

Target reads:

- `T1` = `/root/.agents/skills/gsd-autonomous/SKILL.md`
- `T2` = `/root/.agents/gsd-core/workflows/autonomous.md` (steps initialize → discover_phases → pstack_gate → execute_phase → smart_discuss → iterate → lifecycle → handle_blocker; success_criteria)
- `T3` = `.planning/ROADMAP.md` (v2.4, phases 6–15 + 14.1–14.7, deps + status fields)
- `T4` = `.planning/STATE.md` (frontmatter + Project State + run/pause registers)

## 0. Settled rulings (do not relitigate)

1. **Reliability-first.** Any ambiguity between liveness/progress and correctness resolves toward fail-closed pauses and explicit user decisions (T2 `handle_blocker`, retry ceiling, deferred-verification halt; T1 §4 advisory-vs-required table).
2. **FSM sole authority.** Only one executor owns transition semantics (who may advance, pause, retry, skip). Graph/projections never advance state on their own.
3. **Pauses fixed.** The pause set is closed: grey-area acceptance, blockers, validation requests (+ audit gaps/tech-debt and cleanup approval, which are specializations of the same three). No new pause kind is added by this audit.
4. **Strict additive.** This doc adds a mapping/projection view only. It changes no workflow step, no ROADMAP phase, no STATE field, no gate.

## 1. Working assumption (to be confirmed, not asserted as repo fact)

- **Ultrathink owns FSM execution semantics**: the state machine — states, guarded edges, who fires a transition, retry/defer/blocked accounting — lives in the autonomous lifecycle (T1 objective + T2 steps 3/4/5/6).
- **workflowz owns phase-DAG logic**: the directed graph — which phases exist, their order, `Depends on` edges, parallel-vs-sequential eligibility — lives in the ROADMAP projection (T3 phase headers + T2 discover/iterate re-reads).
- Status of this assumption: **working assumption**. T1–T4 do not name "Ultrathink", "workflowz", or an FSM module; no FSM source file was in scope, so the ownership split is a reconstruction hypothesis grounded in the observed behavior below, not a verified repo fact.

## 2. Division table (FSM vs graph)

| # | Concern | FSM side (Ultrathink execution semantics) | Graph side (workflowz phase-DAG) | Source |
|---|---------|-------------------------------------------|----------------------------------|--------|
| D1 | Phase set & ordering | Consumes ordered queue; never invents phases (T2: "run never adds phases, sweep held until they exist" per T4 q1) | Declares phases + `Depends on` edges; serial roadmap order (T3 all phases; T2 discover sort-by-number) | T2 §2, T3, T4 q1 |
| D2 | Dependency semantics | Enforces `phase_complete !== true` + `verification_status !== "passed"` filter before running | Declares `Depends on: Phase N` per phase header | T2 §2, T3 |
| D3 | Parallel / sequential | Default sequential per-phase `discuss → plan → execute`; overlap only under `--interactive` + flatten=false (Codex-nestable runtimes) | Re-reads ROADMAP after each phase to catch dynamically inserted phases; re-filters queue in iterate | T2 §3/§4, T2 success criteria |
| D4 | Per-phase pipeline | `3a smart-discuss → 3a.5 UI contract → 3b plan → 3b.1 dispatch → 3c execute --no-transition → 3c.5 review/fix → 3d routing → 3d.5 UI review` | Phase node supplies `phase_name, goal, success_criteria` via `roadmap.get-phase` | T2 §3 |
| D5 | Transition authority | `transition.md` after `passed` / human-passed; deferred-verification tables halt autonomous mode | STATE/ROADMAP progress fields written only after SUMMARY + verification exist (T4: "Artifacts decide") | T2 §3d, T4 §Discovery |
| D6 | Verification routing | Branches on canonical `verification.status`: `passed` → continue; `human_needed` → validate-or-defer; `gaps_found` → 1 gap-closure retry then continue-anyway/stop; other → blocker with owner's `next_action` | VERIFICATION.md / SUMMARY.md are the artifacts read; never inferred from logs | T2 §3d |
| D7 | Blocker handling | `handle_blocker`: fix-and-retry / skip / stop; retry ceiling 3 → terminal `needs_human` + STATE `## Needs Human` section | Blocker text recorded in STATE Blockers/Concerns; queue position preserved for `--from` resume | T2 §6, T4 Pause register |
| D8 | Lifecycle sequence | `audit → complete → cleanup` after all (non-deferred) phases complete; `--only`/`--to` partial runs skip lifecycle | Audit file `.planning/v{milestone}-MILESTONE-AUDIT.md` status (`passed`/`gaps_found`/`tech_debt`/missing) drives routing | T2 §5 |
| D9 | Pstack gate (continuous lifecycle) | §4 / T1 §§4a–4d: validate → reconcile(runId) → start-once → record-append-only + emit `[pstack]`; required-vs-advisory fail-closed/fail-open; stop at closeout (`stopped`/`orphaned`) | Never changes phase order/scope/acceptance or the `discuss → plan → execute` sequence; bypass `ULTRATHINK_PSTACK=0` = byte-identical legacy loop | T1 §§Trigger/Timing/Args/Advisory/Lifecycle/Failure, T2 §2.5 |
| D10 | Persistence writes | Append-only STATE lines; minimal CONTEXT when discuss skipped; provenance `summaryLine` appended to SUMMARY; Deferred Verification tables | STATE = FSM projection (position, registers, decisions); ROADMAP = graph projection (phase list, status markers); CONTEXT/PLAN/SUMMARY = per-node evidence | T1 Creates/Updates, T2 §3/§4/§5, T3, T4 |

## 3. Lifecycle → candidate FSM states

Candidate states only — T1–T4 define no explicit FSM module; names in `SmallCaps` are audit labels, quoted strings are the files' own words.

| Lifecycle step (T1/T2) | Candidate FSM state | Entry evidence (must be on disk) | Exit edge |
|---|---|---|---|
| `initialize` (T2 §1) | `INIT` | milestone init JSON (`milestone_version/name/phase_count`, `roadmap_exists`, `state_exists`); startup banner | `initialized` → DISCOVER; missing ROADMAP/STATE → blocked ("Run /gsd:new-milestone") |
| `discover_phases` (T2 §2) | `DISCOVER` | filtered+sorted queue (incomplete = `phase_complete !== true` incl. `verification_status !== passed`, minus deferred, minus from/to/only) | `queue-ready` → PSTACK_GATE; empty queue → `COMPLETE 🎉` terminal |
| `pstack_gate` (T2 §2.5 + T1 §4) | `GATE_PSTACK` | §4d append-only STATE line + `[pstack]` emit (`running`/`degraded`/`skipped`); bypass writes nothing | `running`/`degraded`/`skipped` → EXECUTE (legacy loop unchanged); required-blocked → HANDLE_BLOCKER |
| `execute_phase / 3a discuss` | `DISCUSS` | `${phase}-CONTEXT.md` (`has_context=true`); skip iff pre-existing context or `skip_discuss=true` (+ minimal CONTEXT) | `context-ready` → PLAN; `has_context=false` after discuss → HANDLE_BLOCKER |
| `3a.5 UI contract` | `DISCUSS` (sub-step, non-blocking) | `*-UI-SPEC.md` iff frontend phase needs it | always → PLAN |
| `3b plan` | `PLAN` | `has_plans=true` (re-read `init phase-op`) | `plans-ready` → DISPATCH; `false` → HANDLE_BLOCKER |
| `3b.1 dispatch` | `DISPATCH` | `PhaseDispatchRecord.summaryLine` appended under SUMMARY `## Pstack Dispatch` | `landed`/`vanilla` → EXECUTE; `blocked` → HANDLE_BLOCKER |
| `3c execute` | `EXECUTE` | `Skill(gsd-execute-phase --no-transition)` completed (inline; background only under interactive+flatten=false) | always → REVIEW_FIX |
| `3c.5 review/fix` | `REVIEW_FIX` (advisory) | REVIEW.md frontmatter (`clean`/`skipped` → 3d; findings → `gsd-code-review --fix --auto`); failures non-blocking | always → ROUTE |
| `3d routing` | `ROUTE` | canonical `verification.status` + `next_action` | `passed` → TRANSITION; `human_needed` → VALIDATE_GUARD; `gaps_found` → GAP_GUARD; other → HANDLE_BLOCKER |
| gap closure (≤1 retry) | `GAP_CLOSE` | re-plan `--gaps` + re-execute + re-read status | `passed`/`human_needed` → normal route; still-`gaps_found` → ask continue-anyway (defer) / stop |
| `3d.5 UI review` | `UI_REVIEW` (advisory) | `UI-REVIEW.md` iff active `verify:post` hooks and UI-SPEC gate pass | always → ITERATE |
| `iterate` (T2 §4) | `ITERATE` | fresh `init.manager` + STATE re-read; re-filter; blocker check | next phase → EXECUTE; `--to` reached / `--only` → LIFECYCLE(partial→skip audit); all done → LIFECYCLE; blockers → HANDLE_BLOCKER |
| `lifecycle 5a audit` | `AUDIT` | audit file status: `passed` → auto-continue; `gaps_found`/`tech_debt` → user pause; missing → HANDLE_BLOCKER | continue → COMPLETE_MILESTONE; stop → HANDLE_BLOCKER |
| `5b complete` | `COMPLETE_MILESTONE` | archive `v{milestone}-ROADMAP.md` exists | missing → HANDLE_BLOCKER; else → CLEANUP |
| `5c cleanup` | `CLEANUP` | cleanup's own dry-run + internal user approval (acceptable pause per CTRL-01) | → TEARDOWN |
| `5d teardown` | `TEARDOWN` | `stop(runId)` → `stopped`/`orphaned` appended to STATE + `[pstack]` emit; final banner states truthful pstack status | terminal `COMPLETE 🎉` |
| `handle_blocker` (T2 §6) | `HANDLE_BLOCKER` | user choice: retry (ceiling 3 → `needs_human` + STATE row, halt) / skip (log, iterate) / stop (summary banner + resume command) | retry → failed step; skip → ITERATE; stop → terminal STOPPED |

## 4. Pause-guard list (closed set — fixed, strict additive)

Each pause is a guarded edge: the FSM may not traverse without the named resolution. All originate in T1 ("Pauses only for user decisions (grey area acceptance, blockers, validation requests)") and T2/T4 registers.

| Guard ID | Kind | Trigger (exact) | Edge blocked | Resume command / record |
|---|---|---|---|---|
| PG-1 | grey-area acceptance | smart-discuss batch-table answers need accept/override per area | DISCUSS → PLAN | CONTEXT.md records answers (T2 success: "user accepts or overrides per area") |
| PG-2 | blocker | any phase op fails; `has_context=false`; `has_plans=false`; dispatch `blocked`; non-passed route; STATE Blockers/Concerns present | current state → HANDLE_BLOCKER 3-option ask (retry/skip/stop) | `--from N` resume (T2 §6 banner) |
| PG-3 | validation request | `verification.status == human_needed` | ROUTE → TRANSITION | validate-now (items → All-good→`passed`) or `verification_deferred_human` + `/gsd:verify-work N` (T2 §3d) |
| PG-4 | gaps decision | `verification.status == gaps_found` (incl. after ≤1 closure retry) | ROUTE → TRANSITION | gap-closure / `verification_deferred_gaps` + `/gsd:plan-phase N --gaps` / stop (T2 §3d) |
| PG-5 | audit gaps / tech-debt | audit `gaps_found` or `tech_debt` | AUDIT → COMPLETE_MILESTONE | "Continue anyway/with tech debt" or stop (T2 §5a; T4 D2/P-AMB4 Tier C) |
| PG-6 | cleanup approval | file-deletion decision | CLEANUP → TEARDOWN | cleanup internal dry-run approval (T2 §5c, CTRL-01) |
| PG-7 | required-playbook block (V6) | dispatch record `fallback: blocked` (strict/required unresolvable) | DISPATCH → EXECUTE | HANDLE_BLOCKER with record `reason` (T2 §3b.1) |
| PG-8 | deferred-verification halt | `verification_deferred_human/gaps` recorded | ITERATE → LIFECYCLE (skipped unless non-deferred complete) | resume via recorded command; autonomous stops (T2 §3d/§4) |
| PG-9 | retry-ceiling halt | same phase step fails 3 fix-and-retry attempts | HANDLE_BLOCKER options → terminal `needs_human` | STATE `## Needs Human` row + `/gsd:autonomous --from N` (T2 §6) |

Historical instances of these guards firing (evidence, not new pauses): T4 P-A0 (pin-hash), P-A3 (freeze §8), P-A2/P-U5 (A2 quiet-host blocker), P-P8/AMB-4 (audit Tier C), P-P9 (cleanup list). All are instances of PG-1…PG-6 above.

## 5. Graph responsibilities (workflowz projection)

1. **ROADMAP parse.** Source of phase nodes: number (incl. `12A`, `23.1.2` grammar, T2 §1), name, goal, requirements/success criteria via `roadmap.get-phase` (T2 §2/§3). T3 is the observed instance (18 phases, `Depends on` chains 6→…→15).
2. **Dependencies.** Linear `Depends on` edges (T3 every phase header); execution order = numeric ascending after filter (T2 §2). No branching/fan-out in the observed graph.
3. **Parallel vs sequential.** Sequential default; pipeline overlap only when `INTERACTIVE` + `dispatch-should-flatten=false` (background plan/execute while next discuss runs; barrier before next plan). All other runtimes sequential (T2 §3b/§3c/§4 + success criteria).
4. **Dynamic insertion.** Re-read ROADMAP after each phase (T2 success criteria; T2 §4 re-fetch). Run never adds phases itself (T4 q1/D3 context). Inserted phases (14.1–14.7 in T3) enter via the same discover filter on next iterate.
5. **Progress projection.** `completed_phases / phase_count`, `Phase N/T` banner (with `N > T` fallback), phase-plan table (T2 §2/§3). T3 `Status:`/`Plans:` lines and T4 frontmatter `progress:` are the persisted projection.

## 6. Persistence roles (FSM state vs graph projection)

| Artifact | Role | Writer (observed) | Read authority |
|---|---|---|---|
| `.planning/STATE.md` | **FSM projection**: current phase, status, pause/needs-human/deferred tables, run/step log, decisions D1…, assumptions/ambiguity/pause registers | autonomous loop append-only (§4d one-liner, transition updates, deferred/needs-human rows); pstack host emits, loop appends | T2 §4 (blocker check each iterate), §2.5 reconcile; T4 "Artifacts decide" |
| `.planning/ROADMAP.md` | **Graph projection**: phase DAG + per-phase status/plans markers | updated after each phase's SUMMARY + verification (T4); progress fields reconciled from artifacts | T2 §2 discover, §4 re-read; T3 headers |
| `NN-CONTEXT.md` | Per-node input evidence (discuss output or minimal auto-context) | discuss / minimal-context template (+ commit) | `has_context` gate (T2 §3a) |
| `NN-PLAN.md` | Per-node plan evidence | `gsd-plan-phase` (or `--gaps` closure) | `has_plans` gate (T2 §3b) |
| `NN-SUMMARY.md` (+ VERIFICATION.md, REVIEW.md, UI-SPEC/UI-REVIEW) | Per-node output evidence + provenance (`## Pstack Dispatch summaryLine`) | execute / review / verify / UI hooks | `verification.status` routing (T2 §3d) |
| `.planning/v{M}-MILESTONE-AUDIT.md` + archive `v{M}-ROADMAP.md` | Lifecycle evidence | `gsd-audit-milestone` / `gsd-complete-milestone` | T2 §5a/§5b routing |

Rule (T4 discovery note, T2 reconcile note): **artifacts decide** — when STATE/ROADMAP prose disagrees with phase artifacts, artifacts win and projections are rewritten, never the reverse.

## 7. Verification checks performed (this audit)

- [x] Four target files read in full (T1 all 84 lines; T2 steps 1–6 + success criteria; T3 all phase headers/statuses; T4 frontmatter + registers + run record).
- [x] Division table D1–D10: each row cites ≥1 target file. No row relies on an unread file.
- [x] Pause-guard list PG-1…PG-9: each guard names its exact trigger string and resume command from T2/T4. No new pause kind introduced.
- [x] Unknown list (§8): every artifact/claim outside the four reads is explicitly `unknown` — nothing inferred.
- [x] No implementation, no code edit, no tracker write, no gate/formatter/test invocation (per assignment contract).

## 8. Unknown list (every unfound artifact marked unknown — normative)

| # | Item | Status | Why unknown |
|---|---|---|---|
| U1 | Actual FSM source module (states, transition function, guard predicates) | unknown | No FSM file in target reads; §3 states are candidate labels only |
| U2 | `workflowz` phase-DAG module / schema | unknown | Named only in assignment brief; absent from T1–T4 |
| U3 | `gsd-core/workflows/transition.md` body | unknown | Referenced by T2 §3d but not in target reads |
| U4 | `autonomous-smart-discuss.md`, `autonomous-ui-design-contract.md`, `minimal-context.md` templates | unknown | Referenced by T2 §§3a.5/3b/smart_discuss; not read |
| U5 | `init.milestone-op / init.autonomous / init.manager / init.phase-op / roadmap.* / verification.status / config-get / dispatch-should-flatten / commit` query implementations | unknown | Invoked as shell in T2; implementations not in scope |
| U6 | `dispatchPhasePlaybook / playbookForStage / fleetStageFor / resolveFleetOutcome` + `src/pstack/*` (`background-host.ts`, `dispatcher.ts`, constants) | unknown | Referenced by T1 §§pstack-host/dispatcher and T2 §§3b.1/2.5; sources not read |
| U7 | `gsd-discuss-phase / gsd-plan-phase / gsd-execute-phase / gsd-code-review / gsd-audit-milestone / gsd-complete-milestone / gsd-cleanup / gsd-plan-review-convergence / gsd-verify-work` skill bodies | unknown | Invoked via `Skill()` in T1/T2; bodies not in scope |
| U8 | `response-language-directive.md`, `agent-skills-bootstrap.md`, converge-* step files | unknown | Referenced, not read |
| U9 | Whether Ultrathink / workflowz exist as named repo components | unknown | Absent from T1–T4; §1 split is a working assumption only |
| U10 | Current-tree truth of T3/T4 claims (build/test counts, commit SHAs, Notion/Linear state, PR numbers) | unknown | Read-only audit; nothing re-verified, no commands run |
| U11 | `.planning/STATE.md` lines beyond the ranges returned (≈ frontmatter + decision/run excerpts) and any file under `.planning/phases/`, `milestones/`, `research/`, `graph-module/` | unknown | Outside the four target reads |
| U12 | Any repo fact (paths, APIs, configs) not visible in T1–T4 | unknown | Per contract: no repo facts beyond what files show |

## 9. Counts & deliverable

- Division rows: **10** (D1–D10).
- Pause guards: **9** (PG-1…PG-9, closed set).
- Unknowns: **12** (U1–U12).
- Lifecycle→FSM mappings: **16** rows (§3).
- Path: `docs/design/audit-n1-SPE42104.md` (new file; only file written).
