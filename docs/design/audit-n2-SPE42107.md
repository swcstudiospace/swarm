# Audit N2 — FSM strictness + persistence (SPE-42107)

Ref: https://linear.app/swcstudio/issue/SPE-42107/n2-reconstruct-fsm-strictness-and-persistence
Date: 2026-12-01 · Wave 2 · read-only audit (no implementation, no tracker writes)
Scope: exactly the three target reads; every claim cites one of them; anything else is `unknown`.

Target reads:

- `T1` = `/root/.agents/skills/gsd-autonomous/SKILL.md` (objective, flags, §4 pstack host: trigger/timing/args/advisory-vs-required/lifecycle/failure)
- `T2` = `/root/.agents/gsd-core/workflows/autonomous.md` (steps initialize → discover_phases → pstack_gate → execute_phase → smart_discuss → iterate → lifecycle → handle_blocker; success_criteria)
- `N1` = `docs/design/audit-n1-SPE42104.md` (division table D1–D10, candidate states §3, pause guards PG-1…PG-9, persistence roles §6, unknowns U1–U12)

## 0. Settled rulings (do not relitigate — inherited from N1 §0)

1. **Reliability-first.** Ambiguity resolves toward fail-closed pauses and explicit user decisions.
2. **FSM sole authority.** One executor owns transition semantics; projections never advance state.
3. **Pauses fixed.** The pause set is closed (N1 PG-1…PG-9). This audit adds no pause kind.
4. **Strict additive.** This doc reconstructs strictness/persistence as a mapping view only. It changes no workflow step, no phase, no artifact, no gate.

## 1. Observable state inventory (two vocabularies — do not merge)

The reads define **two** state vocabularies. They are related but not identical; merging them would invent a mapping no file states.

### 1a. GSD-FSM states (T2 steps + N1 §3 candidate labels)

| # | State | Source step | Entry evidence (on disk) |
|---|-------|-------------|--------------------------|
| S1 | `INIT` | T2 §1 | milestone init JSON (`milestone_version/name/phase_count`, `roadmap_exists`, `state_exists`); startup banner |
| S2 | `DISCOVER` | T2 §2 | filtered+sorted queue (incomplete = `phase_complete !== true` incl. `verification_status !== passed`, minus deferred, minus from/to/only) |
| S3 | `GATE_PSTACK` | T2 §2.5 + T1 §4 | §4d append-only STATE line + `[pstack]` emit (`running`/`degraded`/`skipped`); bypass writes nothing |
| S4 | `DISCUSS` | T2 §3a | `${phase}-CONTEXT.md` (`has_context=true`); skip iff pre-existing context or `skip_discuss=true` (+ minimal CONTEXT + commit) |
| S5 | `PLAN` | T2 §3b | `has_plans=true` (re-read `init phase-op`) |
| S6 | `DISPATCH` | T2 §3b.1 | `PhaseDispatchRecord.summaryLine` appended under SUMMARY `## Pstack Dispatch` |
| S7 | `EXECUTE` | T2 §3c | `Skill(gsd-execute-phase --no-transition)` completed (inline; background only under interactive + flatten=false) |
| S8 | `REVIEW_FIX` | T2 §3c.5 | REVIEW.md frontmatter (`clean`/`skipped` → route; findings → `--fix --auto`); failures non-blocking |
| S9 | `ROUTE` | T2 §3d | canonical `verification.status` + `next_action` |
| S10 | `GAP_CLOSE` | T2 §3d (≤1 retry) | re-plan `--gaps` + re-execute + re-read status |
| S11 | `UI_REVIEW` | T2 §3d.5 | `UI-REVIEW.md` iff active `verify:post` hooks and UI-SPEC gate pass |
| S12 | `ITERATE` | T2 §4 | fresh `init.manager` + STATE re-read; re-filter; blocker check |
| S13 | `AUDIT` | T2 §5a | audit file status (`passed`/`gaps_found`/`tech_debt`/missing) |
| S14 | `COMPLETE_MILESTONE` | T2 §5b | archive `v{milestone}-ROADMAP.md` exists |
| S15 | `CLEANUP` | T2 §5c | cleanup's own dry-run + internal user approval |
| S16 | `TEARDOWN` | T2 §5d | `stop(runId)` → `stopped`/`orphaned` appended to STATE + `[pstack]` emit; truthful final banner |
| S17 | `HANDLE_BLOCKER` | T2 §6 | user choice: retry (ceiling 3 → terminal `needs_human` + STATE `## Needs Human` row) / skip / stop |

### 1b. Pstack host lifecycle states (T1 §Lifecycle — host-owned, not GSD-FSM)

Host vocabulary: `validating / running / completed / skipped / degraded / blocked / stopped / orphaned`.
Run identity = `makeRunId(milestoneId, sessionAnchor)`; same run id ⇒ replay/no-op, different run id ⇒ new run.
Constants (T1): `LIVENESS_INTERVAL_MS=1000`, `LIVENESS_THRESHOLD_MS=3000`, `STOP_TIMEOUT_MS=5000`, `MAX_START_ATTEMPTS=2`, `MAX_RESTARTS=1`.
`running` vs `degraded` judged by the liveness predicate only. `stop(runId)` blocking with fixed timeout; timeout/refusal ⇒ `orphaned` + reason + reap action.

**Divergence note (observed, not inferred):** only `running / degraded / skipped / blocked / stopped / orphaned` ever reach STATE via §4d or §5d/§`--only` teardown. `validating` and `completed` never appear as a recorded §4 outcome in T1/T2 prose — see defect F-6.

## 2. Observable events (closed set from T1/T2 prose)

| # | Event | Source |
|---|-------|--------|
| E1 | `args_parsed` (`--from/--to/--only/--interactive/--converge/--cross-ai`, reviewer flags, `--max-cycles N`) | T2 §1, T1 context |
| E2 | `init_ready` (`roadmap_exists && state_exists`, else error exit) | T2 §1 |
| E3 | `queue_ready` (filtered+sorted queue non-empty) / `queue_empty` | T2 §2 |
| E4 | `pstack_bypass` (`ULTRATHINK_PSTACK=0`) | T2 §2.5, T1 fixed-args |
| E5 | `pstack_validated` (`ok` vs `unavailable(reason)`) | T2 §4a |
| E6 | `pstack_reconciled` (recorded `running/completed` → no-op; `degraded/skipped` → honor bypass; none/`blocked`/non-terminal → start) | T2 §4b |
| E7 | `pstack_started` (`running` vs `degraded/blocked/skipped`) | T2 §4c |
| E8 | `has_context=true/false` (incl. after-discuss re-check) | T2 §3a |
| E9 | `skip_discuss=true` (config) | T2 §3a |
| E10 | `has_plans=true/false` (incl. after `--gaps` re-plan) | T2 §3b, §3d |
| E11 | `dispatch_record` (`fallback: blocked` vs `vanilla` vs `landed`) | T2 §3b.1 |
| E12 | `execute_done` (inline or background agent completion) | T2 §3c |
| E13 | `review_status` (`clean`/`skipped`/findings; Skill error caught non-blocking) | T2 §3c.5 |
| E14 | `verify_status` (`passed` / `human_needed` / `gaps_found` / other / `VERIFY_ERROR`) | T2 §3d |
| E15 | `user_answer` (validate-now items → All-good/Found-issues; gap → closure/continue-anyway/stop; audit gaps/debt → continue/stop; blocker → retry/skip/stop; cleanup internal approval) | T2 §3d/§5/§6 |
| E16 | `gap_retry_done` (re-read status after ≤1 closure attempt) | T2 §3d |
| E17 | `hooks_resolved` (`verify:post` `activeHooks` empty/absent vs non-empty; `consumes: UI-SPEC.md` gate) | T2 §3d.5 |
| E18 | `iterate_refilter` (re-fetch manager + STATE; blockers present/absent; `--to` reached; all-done) | T2 §4 |
| E19 | `audit_status` (`passed` / `gaps_found` / `tech_debt` / empty) | T2 §5a |
| E20 | `archive_present/missing` (`v{milestone}-ROADMAP.md`) | T2 §5b |
| E21 | `retry_ceiling_hit` (same phase step failed 3 fix-and-retry attempts) | T2 §6 |
| E22 | `stop_result` (`stopped` vs `orphaned`+reason+reap; or `skipped` when host never started) | T2 §5d, `--only` lifecycle |

## 3. Transition table (guarded edges; `—` = unconditional/proceed)

| # | Edge | Event | Guard (exact prose) | Target |
|---|------|-------|---------------------|--------|
| T-INIT-1 | INIT → DISCOVER | E2 | `roadmap_exists && state_exists`, else error exit ("Run /gsd:new-milestone") | S2 |
| T-DISC-1 | DISCOVER → GATE_PSTACK | E3 | queue non-empty (else `COMPLETE 🎉` terminal, §5) | S3 |
| T-GATE-1 | GATE_PSTACK → DISCUSS | E4/E5/E6/E7 | bypass OR `unavailable(reason)` (record degraded/skipped) OR recorded `running/completed` (no-op) / `degraded/skipped` (honor) OR `start` reaches `running`/`degraded`/`blocked`/`skipped` | S4 |
| T-GATE-2 | GATE_PSTACK → HANDLE_BLOCKER | E7 | required-phase failure → `blocked` pause (proceed-vanilla / fix-and-retry / stop); advisory failure never pauses | S17 |
| T-DIS-1 | DISCUSS → PLAN | E8/E9 | `has_context=true` (pre-existing, post-discuss, or minimal-context write + commit) | S5 |
| T-DIS-2 | DISCUSS → HANDLE_BLOCKER | E8 | `has_context=false` after discuss ("did not produce CONTEXT.md") | S17 |
| T-PLAN-1 | PLAN → DISPATCH | E10 | `has_plans=true` (same gate dispatcher enforces: "no phase PLAN → blocked, 0 units") | S6 |
| T-PLAN-2 | PLAN → HANDLE_BLOCKER | E10 | `has_plans=false` ("did not produce any plans") | S17 |
| T-DISP-1 | DISPATCH → EXECUTE | E11 | `fallback: vanilla` (advisory fail-open) or unit `landed`; `summaryLine` appended first | S7 |
| T-DISP-2 | DISPATCH → HANDLE_BLOCKER | E11 | `fallback: blocked` (strict/required fail-closed) with record `reason`; "Do not proceed to 3c" | S17 |
| T-EXE-1 | EXECUTE → REVIEW_FIX | E12 | — (always; background completion awaited before routing) | S8 |
| T-REV-1 | REVIEW_FIX → ROUTE | E13 | — (always; `clean`/`skipped` proceed, findings auto-fix, Skill failure caught non-blocking) | S9 |
| T-RTE-1 | ROUTE → TEARDOWN-via-transition | E14 | `passed` → run `transition.md`, then iterate | S12 |
| T-RTE-2 | ROUTE → TRANSITION-human | E14+E15 | `human_needed` + "All good — continue" → set `status: passed`, run `transition.md`, iterate | S12 |
| T-RTE-3 | ROUTE → HANDLE_BLOCKER | E14+E15 | `human_needed` + Found-issues / Continue-without-validation (record `verification_deferred_human`) | S17 |
| T-RTE-4 | ROUTE → GAP_CLOSE | E14+E15 | `gaps_found` + "Run gap closure" (≤1 attempt) | S10 |
| T-RTE-5 | ROUTE → HANDLE_BLOCKER | E14+E15 | `gaps_found` + Continue-without-fixing (record `verification_deferred_gaps`) / Stop | S17 |
| T-RTE-6 | ROUTE → HANDLE_BLOCKER | E14 | other status (after execute = real blocker) with owner's `next_action`; or `VERIFY_ERROR` (status outside closed set, #5118) | S17 |
| T-GAP-1 | GAP_CLOSE → ROUTE(normal) | E16 | re-read `passed`/`human_needed` → normal route | S9 |
| T-GAP-2 | GAP_CLOSE → HANDLE_BLOCKER | E10/E16 | re-plan `has_plans=false`, or re-read other/`VERIFY_ERROR` with `next_action` | S17 |
| T-GAP-3 | GAP_CLOSE → HANDLE_BLOCKER | E15 | still `gaps_found` → ask Continue-anyway (record `verification_deferred_gaps`) / Stop | S17 |
| T-UIR-1 | (post-pass) → UI_REVIEW → ITERATE | E17 | `activeHooks` empty/absent → skip silently; hooks advisory regardless of score | S12 |
| T-IT-1 | ITERATE → EXECUTE(next) | E18 | incomplete phases remain, no blockers; re-applies from/to/deferred filters, numeric-ascending sort | S4 |
| T-IT-2 | ITERATE → HANDLE_BLOCKER | E18 | Blockers/Concerns present; or deferred-only remainder ("stopped with deferred…pending") | S17 |
| T-IT-3 | ITERATE → LIFECYCLE-full | E18 | all phases complete (no `--to`/`--only` truncation) | S13 |
| T-IT-4 | ITERATE → LIFECYCLE-partial | E18 | `--to` reached / `--only` (skip audit/complete/cleanup) | S16-teardown-only |
| T-AUD-1 | AUDIT → COMPLETE_MILESTONE | E19 | `passed` → auto-continue (no pause, CTRL-01); `gaps_found`/`tech_debt` + user "Continue anyway/with debt" | S14 |
| T-AUD-2 | AUDIT → HANDLE_BLOCKER | E19+E15 | empty status (missing/malformed) with description; or user "Stop" | S17 |
| T-CMP-1 | COMPLETE_MILESTONE → CLEANUP | E20 | archive exists | S15 |
| T-CMP-2 | COMPLETE_MILESTONE → HANDLE_BLOCKER | E20 | archive missing ("did not produce expected archive files") | S17 |
| T-CLN-1 | CLEANUP → TEARDOWN | E15 | internal dry-run + user approval (acceptable pause, CTRL-01) | S16 |
| T-BLK-1 | HANDLE_BLOCKER → failed-step | E15 | "Fix and retry" (RETRY_COUNT++, ceiling 3) | S4/S5/S7 |
| T-BLK-2 | HANDLE_BLOCKER → ITERATE | E15 | "Skip this phase" (log `⏭ Skipped by user`) | S12 |
| T-BLK-3 | HANDLE_BLOCKER → STOPPED-terminal | E15 | "Stop autonomous mode" (summary banner + resume command) | terminal |
| T-BLK-4 | HANDLE_BLOCKER → NEEDS_HUMAN-terminal | E21 | retry ceiling hit: `needs_human` + STATE `## Needs Human` row, halt | terminal |

### Terminals (observed)

1. `COMPLETE 🎉` — empty queue at discover (T2 §2), or final banner after audit→complete→cleanup→teardown (T2 §5d).
2. `STOPPED` — user stop via handle_blocker (summary + `--from`/`--only`/`--to` resume), T2 §6.
3. `NEEDS_HUMAN` — retry ceiling 3 hits (STATE row + halt), T2 §6.
4. `--to REACHED` — partial stop at iterate, lifecycle skipped, T2 §4.
5. `PHASE ${ONLY} COMPLETE ✓` — single-phase stop, lifecycle skipped, host stopped-or-`skipped`, T2 §5.
6. Deferred halt — `verification_deferred_human/gaps` recorded, autonomous stops, resume via recorded command, T2 §3d/§4.

## 4. Pause-point guards (closed set — inherited from N1 PG-1…PG-9, no additions)

PG-1 grey-area acceptance (DISCUSS→PLAN) · PG-2 blocker 3-option ask · PG-3 validation request (`human_needed`) ·
PG-4 gaps decision (`gaps_found` incl. post-retry) · PG-5 audit gaps/tech-debt · PG-6 cleanup approval ·
PG-7 required-playbook block (`fallback: blocked`) · PG-8 deferred-verification halt · PG-9 retry-ceiling halt.
Each names its exact trigger + resume command in N1 §4; triggers re-verified above as T-RTE-3/4/5, T-AUD-1/2, T-DISP-2, T-IT-2, T-BLK-4. **No new pause kind is introduced.**

## 5. Strictness defects (unresolved edges the reads leave open)

Severity reading: reliability-first means any defect below fails closed (pause/ask) rather than proceeding silently.
None of these changes a step; each is a question for the owning agent (A01 routes).

| # | Class | Finding (with exact prose hook) | Why it is strictness-weak | Fails-closed today? |
|---|-------|---------------------------------|---------------------------|---------------------|
| F-1 | Implicit edge | Dynamic phase insertion: "run never adds phases" (T1/N1-D4) vs "re-reads ROADMAP after each phase to catch dynamically inserted phases" (T2 §4/success criteria). The inserting writer is unnamed in T1/T2. | An external writer mutates the queue mid-run with no named guard or provenance check at re-filter. | Partial — re-filter drops deferred + re-applies from/to, but never validates the inserted phase's origin. |
| F-2 | Implicit edge | `ULTRATHINK_PSTACK=0` bypass: "skip §4c/§4d entirely (write no STATE line, emit no [pstack] line)" (T2 §2.5). | A run with zero §4 trace is indistinguishable on disk from a run that predates the gate; resume (§4b) cannot tell bypass from never-ran. | Yes — degrades to legacy loop explicitly, but the bypass itself is unrecorded. |
| F-3 | Implicit edge | `section_manifest null`-or-`included` conditional step files (`converge-fail-fast/banner/dispatch-bg/dispatch-inline/loop`, T2 §§1/3b); `INTERACTIVE`+`dispatch-should-flatten` inline/background fork (T2 §§3b/3c). | Control flow depends on files/queries outside the three reads; the taken branch leaves no named record in STATE per T1/T2. | Unknown — branch selection is unlogged in the observed prose. |
| F-4 | Unguarded (by design, advisory) | 3a.5 UI contract "Always non-blocking — proceeds to 3b regardless of outcome" (T2 §3a.5); 3c.5 "If either Skill fails, catch… and proceed to 3d" (T2 §3c.5); 3d.5 "Continue to iterate regardless of result — advisory, not blocking" (T2 §3d.5). | Three edges deliberately carry no guard. Correct only while the steps stay advisory; any future "required" UI/review gate would need a new guard or it silently passes. | Yes — explicitly documented as advisory; risk is future tightening without adding a guard. |
| F-5 | Unguarded barrier | Interactive overlap: "Before starting plan for Phase N+1, wait for Phase N's execute agent to complete and handle its post-execution routing" (T2 §4). | The barrier is prose; no predicate names what "complete + routed" means for a background agent (which agent id, what completion token, what happens on agent loss). | Partial — sequential runtimes unaffected; Codex-nested path relies on the prose barrier. |
| F-6 | Dead / unreachable state | Host `validating` and `completed` (T1 vocabulary) have no §4d recording rule and no T2 consumer: §4b matches only `running/completed→no-op`, `degraded/skipped→honor`, none/`blocked`→start. | `validating` is never recorded; `completed` is matched on resume but never written by any stated transition — either dead text or a write rule lives outside the reads. | Unknown — no observed writer; treat `completed` in §4b as defensive, not live. |
| F-7 | Ambiguous state | Recorded `blocked`: "Nothing recorded or recorded `blocked` (or otherwise non-terminal) → continue to §4c" (T2 §4b), while required-failure `blocked` is a pause (T1 failure table + T-GATE-2). | The same word is both a resume-and-retry input and a pause output; the reads never state which `blocked` (gate vs dispatch vs stop-failure) §4b means. | Partial — §4c re-resolves, so a stale `blocked` retries rather than wedging; but the pause's user decision can be re-entered silently. |
| F-8 | Unbounded retry (nested) | Gap closure "limits gap closure to 1 retry" (T2 §3d) + blocker "Fix and retry" ceiling 3 (T2 §6). A gap-closure re-plan failure routes to handle_blocker (T-GAP-2), whose retry loops "back to the failed step" — i.e. back into plan-then-execute, which can re-raise `gaps_found` and re-offer closure. | Each ceiling is bounded locally; the nesting (closure → blocker-retry → closure) has no stated joint bound. | Partial — each loop asks the user at every turn, so it cannot spin silently; but no joint counter is named. |
| F-9 | Unbounded retry (parameter) | `--max-cycles N` forwarded verbatim to convergence (T2 §1); background agent waits have no stated timeout (T2 §§3b/3c/4). | A large N or a hung background agent has no guard in the observed prose. | Unknown — convergence internals and agent timeouts are outside the reads (U-items). |
| F-10 | Memory-only guard state | `RETRY_COUNT`, "kept in memory for the run" (T2 §6). | Crash/resume loses the ceiling counter; re-entry restarts at 0 and grants 3 fresh attempts per step. Reliability-first would persist it; the reads do not. | No — fails open (extra retries) after a crash. See §7 divergence D-M1. |
| F-11 | Unguarded read | "branch on the owner's answer, never on a status word" (#5118, T2 §3d) for any non-`passed`/`human_needed`/`gaps_found` status via `--pick next_action`. | Open-ended status strings are accepted and routed on an unvalidated `next_action` value whose grammar is outside the reads. | Partial — routes to a user-visible blocker pause rather than proceeding; but the `next_action` vocabulary itself is unguarded. |
| F-12 | Silent downgrade edge | Advisory failure: "continue the exact legacy vanilla loop… Never pause" (T1 failure table); recorded `degraded/skipped → honor the recorded bypass` (T2 §4b). | A run can execute entirely vanilla while banners still report phase progress normally; the only trace is the §4d reason line. A reader that misses that line cannot distinguish degraded from healthy. | Partial — recorded, but single-line and easy to overlook; final banner must state truthful status (T2 §5d mitigates at closeout only). |

## 6. Persistence map (writes vs transitions — observed only)

Single-writer rules stated in T1/T2: the host emits status lines, the GSD loop appends them to STATE; dispatcher output is redacted before persist; `summaryLine` append-only under SUMMARY; never rewrite history.

| Transition(s) | STATE.md | ROADMAP.md | CONTEXT.md | PLAN.md | SUMMARY.md (+VERIFICATION/REVIEW/UI-*) | Commit |
|---|---|---|---|---|---|---|
| T-INIT-1 … T-DISC-1 | startup banner + phase-plan table display (T2 §§1–2; display, persistence unstated — unknown if banner is also appended) | — (read: `roadmap.get-phase` per phase) | — | — | — | — |
| T-GATE-1 (§4d) | append exactly one line: command + §4 anchor + outcome (`running`/`degraded`/`skipped` + reason); bypass writes nothing | never rewritten by gate (T2: "never rewrite ROADMAP/STATE/SUMMARY history") | — | — | — | none |
| T-DIS-1 (skip_discuss=true path) | — | — | write minimal CONTEXT from template + placeholders | — | — | `commit "docs(...): auto-generated context (discuss skipped)"` (T2 §3a) |
| T-DIS-1 (discuss path) | — | — | smart/discuss-phase writes CONTEXT (identical output per T2 smart_discuss) | — | — | unknown (no commit stated for this path) |
| T-PLAN-1 | — | — | — | `gsd-plan-phase` (or `--gaps`, or converge workflow) writes PLANs | — | unknown |
| T-DISP-1/2 | — | — | — | — (gate: plan must pre-exist) | append `summaryLine` under `## Pstack Dispatch` (create file if absent); redacted by dispatcher | none stated |
| T-EXE-1 | — | — | — | — | execute-phase outputs (SUMMARY per phase; exact filenames outside reads — unknown) | unknown (`commit_docs` in init JSON parsed but never referenced again in T2 — unknown) |
| T-REV-1 | — | — | — | — | REVIEW.md frontmatter (`clean`/`skipped`/findings) | unknown |
| T-RTE-1/2 (passed) | transition update (N1 D5/T4: "updated after each phase's SUMMARY + verification"; `transition.md` body unknown — U3) | progress fields updated from artifacts ("Artifacts decide", N1 §6) | — | — | VERIFICATION `status: passed` (human All-good rewrites frontmatter, T2 §3d) | unknown |
| T-RTE-3/5 (deferred) | append/update `## Deferred Verification` table (`verification_deferred_human/gaps` + resume cmd) | — | — | — | — | none stated |
| T-GAP-1…3 | — (no STATE write stated for closure itself) | — | — | `--gaps` re-plan writes | re-execute outputs; re-read status | unknown |
| T-IT-1/2/3/4 | re-read fresh (single `init.manager` fetch backs JSON re-filter + raw re-read); blocker check on Blockers/Concerns | re-read after each phase (catch inserted phases) | — | — | — | none |
| T-AUD-1/2 | — | — | — | — | `.planning/v{M}-MILESTONE-AUDIT.md` (`status:` grepped) | unknown |
| T-CMP-1/2 | — | — | — | — | archive `v{M}-ROADMAP.md` verified by `ls` | produced by `gsd-complete-milestone` (mechanism unknown) |
| T-BLK-1/2/3 | skip logs `Phase N ⏭ Skipped by user`; stop summary + resume command display | — | — | — | — | none stated |
| T-BLK-4 | append/update `## Needs Human` row (`needs_human` + `resolve blocker, then /gsd:autonomous --from N`) + stopped-summary banner | — | — | — | — | none stated |
| T-CLN-1 → TEARDOWN (§5d/`--only`) | append `stopped`/`orphaned` (+reason+reap) + emit `[pstack] <state>`; bypass/degraded/skipped runs report `skipped`, no stop call | — | — | — | final banner states truthful pstack status (never `completed` on failure) | none stated |

Atomicity notes (observed): §4d is "exactly one line… append-only"; `summaryLine` is "append only"; deferred/needs-human rows are "append/update" (append vs update ambiguity — see §7). No multi-file transaction is stated anywhere in T1/T2.

## 7. Atomicity / crash / re-entry / idempotency + filesystem-vs-memory divergence

### Crash windows (each is a question, not a finding against code)

1. **C-1 dispatch→SUMMARY gap.** T-DISP-1 records the `summaryLine` before proceeding to 3c. A crash between the dispatcher returning and the SUMMARY append loses provenance with no stated recovery (re-dispatch would re-append; dedup rule unstated — unknown).
2. **C-2 transition fan-out.** The `passed` route runs `transition.md` then iterates; N1 D5 says STATE + ROADMAP update after SUMMARY + verification. The `transition.md` body is unread (U3), so whether STATE and ROADMAP update atomically, and which one wins on a mid-write crash, is **unknown**.
3. **C-3 deferred write vs halt.** T-RTE-3/5 append the Deferred table "then handle_blocker: …stopped". A crash between the table write and the stop banner leaves the deferred row with no stop record; re-entry drops the phase via the deferred map (T2 §2) — safe direction (fail-closed), but the run's stop is unrecorded.
4. **C-4 ceiling loss (D-M1).** `RETRY_COUNT` is memory-only (F-10). Any crash/resume resets it — the one defect in this audit that fails open rather than closed.
5. **C-5 background-handle loss (D-M2).** Interactive overlap holds plan/execute progress inside background agents while the main loop holds only `task_id`s (T2 §§3b/3c/4). A crash loses the in-flight agent; the phase artifacts (PLAN/SUMMARY presence via `init phase-op`) are the only re-entry signal, and the reads never state whether a half-written PLAN from a killed agent reads as `has_plans=true` or `false` — **unknown**.
6. **C-6 run-id replay.** `reconcile(runId, recordedOutcome)` replays same-run-id as no-op and restarts a dead handle under the same run id (T1 reconcile nuance) with `MAX_RESTARTS=1`. The session-anchor source and the liveness probe mechanism are outside the reads (U-items), so whether two resumed CLIs can mint the same run id is **unknown**; the `MAX_*` bounds are the only stated guard.

### Re-entry rules (stated — the return path)

| Re-entry | Source | Resume command |
|---|---|---|
| Next incomplete phase | T2 §6 stop banner | `/gsd:autonomous --from N` (preserving `--to`/`--only`) |
| Human validation deferred | T2 §3d Deferred table | `/gsd:verify-work N` |
| Gaps deferred | T2 §3d Deferred table | `/gsd:plan-phase N --gaps` |
| Needs-human | T2 §6 `## Needs Human` row | resolve blocker, then `/gsd:autonomous --from N` |
| Single-phase rerun | T2 §§1/5 | `/gsd:autonomous --only N` (lifecycle skipped) |
| Range rerun | T2 §§1/4 | `/gsd:autonomous --from M --to N` |
| Pstack resume | T2 §4b + T1 reconcile | same run id → no-op/restart (bounded); different run id → new run; recorded `degraded/skipped` → honor bypass |

### Idempotency (stated)

- `start(runId)` idempotent: second call same run id returns live handle + one logged no-op (T2 §4c).
- Same recorded `running` + live handle ⇒ replay/no-op; recorded `running` + dead handle ⇒ bounded restart, same run id (T1 D-21 nuance).
- `stop(runId)` blocking with fixed timeout; refusal ⇒ `orphaned`, never silent success (T1/T2 §5d).
- Deferred-phase drop on re-entry is idempotent (map-driven skip, T2 §2).
- Append-only lines (§4d, `summaryLine`) are **not** deduplicated by any stated rule — replay safety comes from §4b happening *before* §4c/§4d, not from idempotent writes.

### Filesystem vs memory (divergence map)

| # | Memory holder | Filesystem truth | Divergence window | Re-sync rule (stated?) |
|---|---|---|---|---|
| D-M1 | `RETRY_COUNT` (per phase+step, T2 §6) | `## Needs Human` row (only at ceiling) | Entire run: crash loses all counts | None — restarts at 0. Fails open (F-10). |
| D-M2 | Background agent task_ids + in-flight plan/execute (T2 §§3b/3c) | `has_context`/`has_plans`/SUMMARY presence via `init phase-op` | Discuss-N+1-overlap window; crash loses handles | Barrier: wait + re-verify before routing (prose only, F-5). |
| D-M3 | `INIT_MANAGER`/`INIT_AUTONOMOUS`/`PHASE_STATE` JSON snapshots | STATE.md / ROADMAP.md on disk | Between fetches; a concurrent writer (F-1) changes disk under the snapshot | Re-fetch every iterate + fresh STATE re-read (T2 §4 mitigates; within-phase window remains). |
| D-M4 | `STATE_CONTENT` deferred map parsed at discover | `## Deferred Verification` table | Deferred table edited mid-run (by the run itself at T-RTE-3/5) | Re-parsed from fresh STATE each iterate (T2 §4) — converges next loop. |
| D-M5 | `VERIFY_STATUS` shell var per iteration (reset each loop, T2 §3d) | VERIFICATION.md frontmatter | Human All-good rewrites `status: passed` on disk; var holds pre-answer value until re-read | Explicit re-read after closure/re-plan (T2 §3d); the human path sets status then routes without a stated re-read — single-writer is the user, accepted. |

## 8. Unknown list (every unfound item marked unknown — normative)

Inherited from N1 U1–U12 (still unread, still unknown): FSM source module · workflowz module · `transition.md` body ·
`autonomous-smart-discuss.md` / `autonomous-ui-design-contract.md` / `minimal-context.md` templates ·
`init.*` / `roadmap.*` / `verification.status` / `config-get` / `dispatch-should-flatten` / `commit` implementations ·
`dispatchPhasePlaybook` / `playbookForStage` / `fleetStageFor` / `resolveFleetOutcome` / `src/pstack/*` ·
all `Skill()` bodies · `response-language-directive.md` / `agent-skills-bootstrap.md` / converge-* step files ·
Ultrathink-vs-workflowz repo existence · live-tree truth of any claim · STATE lines beyond N1's ranges · any repo fact outside T1/T2/N1.

New unknowns surfaced by this audit (also normative):

| # | Item | Status | Why unknown |
|---|---|--------|-------------|
| V1 | Whether `transition.md` updates STATE+ROADMAP atomically | unknown | Body not in reads (N1 U3); §6 fan-out order unstated |
| V2 | `makeRunId` session-anchor source; liveness probe mechanism; `redactSecrets`/`resolveSubagentFleet` internals | unknown | Named in T1, sources outside reads |
| V3 | `commit_docs` (parsed in init JSON, never referenced again) and per-path commit rules (which artifact writes commit, with what message) | unknown | Only the minimal-context commit is stated (T2 §3a) |
| V4 | Background-agent completion token / loss handling; half-written PLAN visibility via `init phase-op` | unknown | T2 names task_ids + wait, no token or failure semantic |
| V5 | `--pick next_action` vocabulary/grammar for open-ended verification statuses | unknown | T2 cites the flag, not the value set (#5118) |
| V6 | Dedup rule for replayed §4d lines / `summaryLine` appends | unknown | No dedup stated; safety argued via §4b ordering only |
| V7 | `section_manifest` producer and `converge-*` step bodies; `dispatch-should-flatten` capability source (#1708) | unknown | Referenced, not read |
| V8 | `verify:post`/`execute:post` hook registry contents; `UI-SPEC.md` gate producer | unknown | Resolved at runtime via `render-hooks`; registry outside reads |
| V9 | Phase-number grammar edge cases in filters (`12A`, `23.1.2` numeric compare with letter/dotted segments) | unknown | Grammar cited (#4748) but comparison semantics for suffixed numbers unstated in the filter prose |
| V10 | `## Deferred Verification` append-vs-update semantics (when append, when update, keyed on what) | unknown | T2 says "append/update" without the key rule |

## 9. Counts & deliverable

- States: **17** GSD-FSM (S1–S17) + **8** host lifecycle states (§1b, 2 with no recording rule — F-6).
- Events: **22** (E1–E22). Transitions: **30** (T-*-* table §3). Terminals: **6** (§3).
- Pause guards: **9** (PG-1…PG-9, closed, inherited — §4).
- Strictness defects: **12** (F-1…F-12: 3 implicit-edge, 3 unguarded-advisory + 1 barrier + 1 read, 1 dead-state, 1 ambiguous, 2 unbounded-retry, 1 memory-only, 1 silent-downgrade).
- Persistence rows: **16** transition-groups mapped across STATE/ROADMAP/CONTEXT/PLAN/SUMMARY (§6).
- Crash windows: **6** (C-1…C-6); memory-vs-filesystem divergences: **5** (D-M1…D-M5); of which failing open: **1** (D-M1/F-10).
- Unknowns: **12** inherited + **10** new (V1–V10).
- Return path: §7 re-entry table (7 rows, each with exact resume command).
- Path: `docs/design/audit-n2-SPE42107.md` (new file; only file written).
