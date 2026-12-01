# Audit N7 — Sequence wave-based execution plan (SPE-42110)

Ref: https://linear.app/swcstudio/issue/SPE-42110/n7-sequence-wave-based-execution-plan
Date: 2026-12-01 · Wave 4 · read-only audit (no implementation, no tracker writes, no gates/formatters/tests)
Scope: exactly the three target reads; every claim cites one of them; anything else is `unknown`.
Contract: no code edits; this new doc is the only file written (file-disjoint with sibling Wave-4 lanes).

Target reads:

- `T1` = `docs/design/audit-n4-SPE42108.md` (lifecycle S1–S20, failures F1–F12, controls, gaps G1–G8, return §6)
- `T2` = `docs/design/audit-n5-SPE42106.md` (clusters A–D, gates D-*/E-*, return paths `R-EVIDENCE`/`R-USER`/`R-SCOPE`)
- `T3` = `docs/design/audit-n6-SPE42109.md` (ranked candidates H/E/S/O/R/V/X, scores, P0/P1/P2/Defer order §9)

Sibling kinship: N7 does not re-decide N4–N6. It sequences T3's ranked candidates into
execution waves under T2's gates and T1's failure/return evidence. A unit that needs a new
pause kind, a second transition authority, a liveness-over-correctness shortcut, or a
non-additive change is not sequenced for build — it sits in Wave 3 evaluation-only or returns
via §7 before any design begins.

## 0. Settled rulings (do not relitigate — inherited from T1 §0 / T2 §0 / T3 §0)

1. **Reliability-first (q1).** Ambiguity resolves toward fail-closed pauses and explicit user decisions (T1 F7/F8/PG; T2 §5 precedence; T3 §0).
2. **FSM sole authority (q2).** One executor owns transition semantics. Graph answers only **what-order / what-runs**; never advances state (T3 §0; T2 B-cluster).
3. **Strict additive (q3).** This doc is a sequencing overlay only. It changes no workflow step, no ROADMAP phase, no STATE field, no contract, no gate (T1 §0.4; T2 §0; T3 §0).
4. **Pauses fixed (q4).** The pause set is closed (T1 §4 PG-1…PG-9). Every human ask below routes through an existing PG guard; no new pause kind is introduced by N7.

Enforcement: Wave 1/2 units all carry `FS ≥ 4` per T3 scoring; any unit with `FS ≤ 2`
(T3 E2, X4, X1) is confined to Wave 3 evaluation-only as BLOCKED and is not buildable
without an `R-USER` + `R-SCOPE` ruling first.

## 1. Wave 1 — Correctness / determinism first (buildable, in order)

Exit rule: every unit green (gate PASS + verification check) before Wave 2 starts.
Units are file-disjoint by owner artifact; later units depend on earlier units in this wave.

| Unit | T3 candidate (score, mark) | Owner artifact (future, disjoint) | Change (strict-additive, one sentence) | Verification (per unit) | T2 gate needed |
|---|---|---|---|---|---|
| W1-1 | E1 DAG validation contract (33, VERIFIED-GAP; T3 §3) | `docs/design/n7-w1-e1-dag-validation.md` | Add advisory pre-DISCOVER lint (orphan/dangling/self-loop/duplicate/empty/missing-`start_node`); hard-fail only `empty`/`duplicate-id` in v1, rest warn-first (T3 §3 E1). | Lint screens the live linear ROADMAP without rejecting it; violations route via existing PG-2 like T1 F3 (T1 §2). | E-C5 (schema or "markdown is the schema"; T2 C5) |
| W1-2 | H1 Persist `RETRY_COUNT` (32, VERIFIED-GAP; T3 §2) | `docs/design/n7-w1-h1-retry-durability.md` | Add append-only `retry <phase>/<step> <n>` STATE lines; reader takes max; ceiling value + PG-9 halt unchanged (T3 §2 H1; T1 F8/G8). | Crash-resume re-derives the same ceiling; no 3-fresh-retries-per-resume (T1 §3 G8/F8). | E-C1/E-C2 scoped + D-D1 single-writer assumed (T2 C1/D1) |
| W1-3 | H2 Replay-safe §4d/`summaryLine` dedup key (31, VERIFIED-GAP; T3 §2) | `docs/design/n7-w1-h2-dedup-key.md` | Add `runId` + phase key columns; §4b/§4d skip duplicate append when key present (T3 §2 H2; T1 V6/C-1). | Re-dispatch with same key appends nothing; legacy grep still matches (T3 §2 H2). | E-C4 anchor source (`makeRunId` stability; T2 C4) |
| W1-4 | H3 Disambiguate three `blocked` senses (31, VERIFIED-GAP; T3 §2) | `docs/design/n7-w1-h3-blocked-senses.md` | Rename in prose/records only (`pstack.blocked`/`dispatch.blocked`/`stop.blocked`); §4b matches only `pstack.*` (T3 §2 H3; T1 F-7). | Old bare-`blocked` lines read as `pstack.blocked` (safe direction = retry, never silent advance; T3 §2 H3). | None (docs-only; T3 §2 H3) |
| W1-5 | V1 `CycleError` payload + handler → PG-2 (29, VERIFIED-GAP; T3 §7) | `docs/design/n7-w1-v1-cycleerror.md` | Add cycle-path payload (nodes + edges) + handler branch routing to PG-2; graph never self-repairs (T3 §7 V1). | Cycle without edge set refuses to close the ask as actionable (T3 §7 V1; cf. T1 G1). | `R-EVIDENCE` payload + throw/catch sites quoted, not paraphrased (T2 C5/B2) |
| W1-6 | V3 Machine-readable terminal contract (28, VERIFIED-GAP; T3 §7) | `docs/design/n7-w1-v3-terminal-contract.md` | Add sidecar result artifact (exit code / result JSON) echoing `banner_prefix`; banners stay canonical until v1 pinned (T3 §7 V3; T1 §6 return). | Wrapper distinguishes `COMPLETE`/`STOPPED`/`needs_human` without banner parsing (T1 G7 closed; T3 §7 V3). | None (additive projection; T3 §7 V3) |
| W1-7 | H4 Overlap barrier token (27, VERIFIED-GAP; T3 §2) | `docs/design/n7-w1-h4-barrier-token.md` | Name the Codex-only barrier evidence (which agent, what completion + routing-proof token, loss → PG-2); sequential runtimes excluded (T3 §2 H4; T1 S14/F5). | plan(N+1) cannot start before routing(N) complete; half-written PLAN never reads as done (T3 §2 H4). | E-C3 agent-handle semantics for the overlap path (T2 C3) |
| W1-8 | V2 `next_action` vocabulary grammar (27, VERIFIED-GAP; T3 §7) | `docs/design/n7-w1-v2-next-action.md` | Add grammar doc + empty-value branch ("owner gave no action", still pauses q1; T3 §7 V2; T1 G1). | Unknown value routes to blocker with raw value quoted, never coerced to a status word (T1 F1 discipline; T3 §7 V2). | `R-EVIDENCE` value-set enumeration (T2 C-cluster) |
| W1-9 | V4 Skip-marker schema (26, VERIFIED-GAP; T3 §7) | `docs/design/n7-w1-v4-skip-marker.md` | Add durable skip-marker field/row the iterate re-filter excludes, mirroring the deferred map (T3 §7 V4; T1 G2). | Skip-without-marker warns fail-closed; skipped phases stay skipped (T1 G2 closed; T3 §7 V4). | E-C3 which skill sets the flag (T2 C3) |

Wave 1 order rationale: T3 §9 P0 first (E1→H1→H2/H3→V1→V3), then P1 validation/hardening
(H4, V2, V4) that each need one bounded `R-EVIDENCE` (T3 §9 P1).

## 2. Wave 2 — Observability / recovery second (buildable, depends on Wave 1)

Entry: Wave 1 green. Units file-disjoint by owner artifact; each depends on all of Wave 1
plus earlier units in this wave. Telemetry never gates advancement (T3 §5 O1 posture).

| Unit | T3 candidate (score, mark) | Owner artifact (future, disjoint) | Change (strict-additive, one sentence) | Verification (per unit) | T2 gate needed |
|---|---|---|---|---|---|
| W2-1 | O1 Graph execution telemetry (29, VERIFIED-GAP; T3 §5) | `docs/design/n7-w2-o1-telemetry.md` | Append per-wave timing / queue-depth / stall lines after transitions; stall fires a PG-2 ask, never auto-skip (T3 §5 O1; T1 F-4 pattern). | Telemetry write failure never blocks the run; thresholds copied verbatim from the D-D4 bound table (T3 §5 O1). | D-D4 detector threshold (file-append needs none; store-backed needs D-D1/D-D3; T3 §5 O1) |
| W2-2 | S3 Per-skill timeout + backoff (27, VERIFIED-GAP; T3 §4) | `docs/design/n7-w2-s3-timeouts.md` | Add permissive-then-enforce timeout columns per on-path skill; timeout fires as skill-failure input to existing PG-2 edges, hooks stay non-blocking (T3 §4 S3; T1 G3). | Hung skill escalates to pause (q1), never kill-and-continue; unset = legacy unbounded (T3 §4 S3). | D-D4 bound values + E-C3 on-path skills (T3 §4 S3) |
| W2-3 | O2 Sequenced STATE appends + torn-line detector (27, VERIFIED-GAP; T3 §5) | `docs/design/n7-w2-o2-sequenced-appends.md` | Add `seq=` prefix per milestone run; legacy lines sort-first, gaps warn never halt (T3 §5 O2; T1 G4). | Torn/dup append detected without lock; reader rule pinned (T1 G4 closed; T3 §5 O2). | D-D1 single-writer held (T2 D1) |
| W2-4 | O3 Retention / rotation + redaction audit (27, HYPOTHESIS; T3 §5) | `docs/design/n7-w2-o3-retention.md` | Add retention policy covering telemetry only (never CONTEXT/PLAN/SUMMARY/STATE) + redaction call-site audit (T3 §5 O3). | Rotation cannot delete resume evidence (artifacts-decide intact, T1 §3); secret-shaped text never persists silently (T3 §5 O3). | `R-EVIDENCE` redaction sites + D-D4 retention values (T3 §5 O3) |
| W2-5 | S2 Bounded fan-out + fan-in join (25, VERIFIED-GAP; T3 §4) | `docs/design/n7-w2-s2-fanin-join.md` | Add bound/join fields defaulting to current sequential behavior; join is an FSM barrier, partial failure → PG-2 per wave (T3 §4 S2). | First-wins/quorum only with explicit `R-USER`; default barrier (all-units-routed) per q1 (T3 §4 S2). | `R-EVIDENCE` oracle test body, then `R-USER` join choice (T3 §4 S2) |
| W2-6 | R4 Run-id mint + reconcile hardening (25, VERIFIED-GAP; T3 §6) | `docs/design/n7-w2-r4-runid.md` | Document anchor/probe provenance + restate `MAX_*` bounds; reconcile rule unchanged (T3 §6 R4; T1 C-6/V2). | Two resumed CLIs cannot claim one live handle silently; same-host bound documented (T3 §6 R4). | E-C4 `makeRunId`/probe/`redactSecrets` internals (T2 C4) |
| W2-7 | R3 `transition.md` fan-out order + winner rule (24, VERIFIED-GAP; T3 §6) | `docs/design/n7-w2-r3-fanout-order.md` | Document STATE+ROADMAP write order + idempotent rewrite (SUMMARY+VERIFICATION win; projections rewritten on iterate; T3 §6 R3; T1 §3). | Mid-write crash recovers via artifacts-decide, never blind re-fire (T1 §3; T3 §6 R3). | E-C2 routing table quoted verbatim first (T2 C2) |

## 3. Wave 3 — Expressiveness / scheduling last (evaluation-only, no build commitment)

Entry: Waves 1–2 green. Output per unit is a decision memo against its T2 gate, not an
implementation plan. Any move to build requires a fresh `R-USER` + `R-SCOPE` ruling and a
new sequencing doc; silence is not approval (T2 §5).

| Unit | T3 candidate (score, status) | Owner artifact (future, disjoint) | Evaluation question (not a change) | T2 gate that must pass first |
|---|---|---|---|---|
| W3-1 | S1 Wave-eligibility as advisory projection (31, HYPOTHESIS; T3 §4) | `docs/design/n7-w3-s1-wave-eligibility-eval.md` | Pin projection fields only (`ready_position`), stamp `advisory: waves do not advance state` (T3 §4 S1; q2). | E-C5 + N-U1 signature/body scoped (T3 §4 S1) |
| W3-2 | R1 Subgraph-scoped retry (22, DEFER; T3 §6) | `docs/design/n7-w3-r1-subgraph-retry-eval.md` | Joint-bound analysis (gap-closure ≤1 × blocker-retry ≤3 nesting, T1 F-8) + successor-invalidation rule. | H1+H2+S2 landed + E-C1/E-C3 + `R-USER` joint bound (T3 §6 R1) |
| W3-3 | R2 Graph-level replay operator (21, DEFER; T3 §6) | `docs/design/n7-w3-r2-replay-eval.md` | Determinism statement (tie-break rule) + replay-as-`--from N` comparison. | R1 scoped + oracle body + tie-break ruled (T3 §6 R2) |
| W3-4 | E3 Priority/weight/deadline + dispatch (15, DEFER; T3 §3) | `docs/design/n7-w3-e3-priority-eval.md` | Precedence analysis (wave-vs-priority) + deferred-exclusion-first proof. | D-D4 envelope + wave-vs-priority decision (T3 §3 E3) |
| W3-5 | S4 Max parallelism / pool / backpressure (16, DEFER; T3 §4) | `docs/design/n7-w3-s4-parallelism-eval.md` | Shed-accounting proof (every shed unit gets a STATE row + resume; T3 §4 S4). | S1+S2+S3 landed + D-D1/D-D4 ruled (T3 §4 S4) |
| W3-6 | X2 Artifact lineage sidecar (18, DEFER; T3 §8) | `docs/design/n7-w3-x2-lineage-eval.md` | Lineage-vs-linkage separation (`predecessor_links` not conflated; T3 §8 X2) + advisory-until-ruled policy. | O1+V4 landed + E-C3/D-D3 (T3 §8 X2) |
| W3-7 | X3 Critical-path optimizer (18, DEFER; T3 §8) | `docs/design/n7-w3-x3-critical-path-eval.md` | Advisory-only charter + deferred-exclusion guard (same mitigation as E3; T3 §8 X3). | S1 pinned + determinism ruled (T3 §8 X3) |
| W3-8 | E2 Conditional edges (12, BLOCKED; T3 §3) | `docs/design/n7-w3-e2-conditional-eval.md` | BLOCKED as drawn (needs branch evaluator + routing rule; no PG covers predicate-false vs error; T3 §3 E2). | D-A1 + E-C5 + `R-USER` + `R-SCOPE` (T3 §3 E2) |
| W3-9 | X4 Incremental expansion API (14, BLOCKED; T3 §8) | `docs/design/n7-w3-x4-expansion-eval.md` | BLOCKED as drawn (mid-run insert bypasses DISCOVER unless re-derived via ITERATE + provenance; T3 §8 X4). | D-A1 + E-C5 + B3 + `R-USER` reconciling "run never adds phases" (T3 §8 X4) |
| W3-10 | X1 Memoization / caching (13, BLOCKED; T3 §8) | `docs/design/n7-w3-x1-memoization-eval.md` | BLOCKED as drawn (cache-hit skipping ROUTE verification = second authority, q2; T3 §8 X1). | X2+R2+D-D4/B3 chain + `R-USER` (T3 §8 X1) |

## 4. Dependencies (later waves depend on earlier)

- Wave 2 entry: all Wave-1 units PASS (each gate in §1 table answered; V1/V2/V4 handler
  texts quoted, not paraphrased — T2 E-gate discipline).
- Wave 3 entry: Waves 1–2 green; Wave 3 units then evaluate in listed order
  (W3-1 → W3-7 → W3-8/9/10), because R1/R2 need S2 + H1/H2 (T3 §6), X1 needs X2 + R2
  (T3 §8), and S4 needs S1 + S2 + S3 (T3 §4).
- Cross-wave pins: S2 (W2-5) needs the W1-6 terminal contract only for wrapper
  observability, not for join semantics; R3 (W2-7) needs W1-2/W1-3 durability + dedup
  before its winner rule is writable; W3-2/W3-3 need the full Wave-2 recovery lane first
  (T3 §§4/6 chains).

## 5. Non-goals (explicit — out of scope for all three waves)

1. **No autonomous-behavior change.** The `discuss → plan → execute` sequence, the
   dispatch playbook selection, and the ROUTE/HANDLE_BLOCKER edges are not altered;
   every unit is an additive record, lint, payload, or projection (q3; T1 §3 non-goals;
   T3 §0).
2. **No pause relaxation.** No pause is removed, merged, auto-answered, or bypassed;
   every new ask routes through the existing PG-1…PG-9 set (q4; T1 §4; T2 §0; T3 §0).
   The T1 G5 bypass surface (bypass flags, `vanilla` fallback, `--after-fingerprint`,
   workflow toggles) stays guarded exactly as documented (T1 §5 G5).
3. **No new dependencies.** No new runtime, daemon, store, protocol, or package; S4/X1
   pool/cache surfaces stay in Wave-3 evaluation and are not built (T3 §§4/8 OC/IR
   rationale; T2 D-envelope).
4. **No STATE/ROADMAP rewrite.** No field rename, no history rewrite, no edge-grammar
   change, no insertion-authority change; projections are rewritten only by the existing
   artifacts-decide rule on disagreement (T1 §3; T2 B3; T3 §6 R3). The 14.x insertion
   writer question stays with T2 E-C5/B3 and is not decided here.
5. **No second authority, no new pause kind, no liveness shortcut.** Anything requiring
   one returns via §7 before design (q1/q2/q4; T2 §5; T3 §8 BLOCKED marks).

## 6. Evidence / decision needed per upgrade (summary — details in §§1–3 tables)

- W1-1: E-C5 · W1-2: E-C1/E-C2 + D-D1 · W1-3: E-C4 · W1-4: none · W1-5: payload/throw-site
  evidence · W1-6: none · W1-7: E-C3 · W1-8: value-set evidence · W1-9: E-C3.
- W2-1: D-D4 (store-backed adds D-D1/D-D3) · W2-2: D-D4 + E-C3 · W2-3: D-D1 · W2-4:
  redaction evidence + D-D4 · W2-5: oracle evidence then `R-USER` · W2-6: E-C4 ·
  W2-7: E-C2 verbatim first.
- W3 all: evaluation-only; build needs the listed T2 gate plus `R-USER` and, for
  contract/authority changes (W3-4…W3-10), `R-SCOPE` (T2 §5; T3 §§3/4/6/8).

Absence is a finding, not a failure: where a body does not exist, record the absence
explicitly and continue to `R-USER` where the gate requires it (T2 §5).

## 7. Return paths (normative — from T2 §5, via T3 §8)

- **`R-EVIDENCE`** — bounded read-only return: one file or one command per gate, cite it,
  re-evaluate. Successor: gate PASS with citation, or escalation to `R-USER`.
- **`R-USER`** — human-decision return through an existing PG-1…PG-9 guard; the ask quotes
  the gate ID, the options (strict-additive default named), and the resume record location
  (STATE Pause register / CONTEXT answer table). No new pause kind (q4).
- **`R-SCOPE`** — cut-line return to A01/owner when a gate reveals a non-additive change, a
  second authority, a new pause, or >20% committed-scope movement. The design stops; the
  scope question goes to the owner, never silent narrowing.
- Operator return (terminal banners, from T1 §6): `COMPLETE 🎉` (all-done / lifecycle),
  `PHASE N COMPLETE ✓` (`--only`), `--to REACHED`, `STOPPED`, `needs_human`, deferred
  `verification_deferred_human/gaps` rows — each carrying its exact resume command
  (`--from N` / `--only N` / `/gsd:verify-work N` / `/gsd:plan-phase N --gaps` /
  `/gsd:audit-milestone` → `/gsd:complete-milestone`).

Precedence: q1 reliability-first overrides schedule pressure on every path; q2 forbids any
return that invents a parallel authority; q3 keeps every return additive; q4 forces every
human ask into PG-1…PG-9 (T2 §5).

## 8. Verification performed (this audit)

- [x] Three target files read in full (T1 §§0–9; T2 §§0–7; T3 §§0–12 incl. tail lines 301–308).
- [x] Every unit cites ≥1 T3 candidate ID with score/mark and ≥1 T1 failure/gap or T2 gate ID; BLOCKED/DEFER marks carried verbatim from T3 §§3/4/6/8.
- [x] Waves ordered per assignment (correctness → observability/recovery → expressiveness/scheduling evaluation-only) following T3 §9 P0/P1/P2/Defer within each wave; every Wave-3 unit marked evaluation-only with its build-blocking gate named.
- [x] Owner artifacts file-disjoint across all 26 units (no two units share a path; none collides with an existing `docs/design/*` file); each unit states change + verification + gate.
- [x] Non-goals §5 explicit (no behavior change, no pause relaxation, no new deps, no STATE/ROADMAP rewrite + authority/pause/liveness bar).
- [x] No implementation, no code edit, no tracker write, no gate/formatter/test invocation. Only file written: this doc.

## 9. Unknown list (carried, not resolved)

Inherited: T1 U1–U10 (FSM module, workflowz module, `transition.md`, templates/steps,
query/playbook impls, pstack sources, skill bodies incl. skip-marker writes, atomicity/
timeouts/exit-code, tree truth, out-of-scope facts) · T2 clusters A–D gates
(D-A1/A2/B3/D1/D4 decisions; E-A3/B1/B2/C1–C6/D2/D3/D5 evidence) · T3 `[HYPOTHESIS]`
marks (E2–E3, S1, S4, O3, R1–R2, X1–X4), each naming the T2 gate that would resolve it.
N7 adds no new unknown beyond the Wave-3 evaluation questions in §3.

## 10. Counts & deliverable

- Waves: **3** (Wave 1: 9 buildable units; Wave 2: 7 buildable units; Wave 3: 10 evaluation-only memos).
- Units: **26** (matches T3's 26 candidates; every T3 candidate appears in exactly one unit).
- T3 P0 coverage: all 8 P0 items in Waves 1–2 build position (E1, H1, H2, H3, S1→W3-1 eval per scheduling-last rule, O1, V1, V3).
- Scheduling-last adjustment (per assignment, deviating from T3 §9 pure-score order): S1 (31) moves to Wave-3 evaluation although P0 by score, because wave semantics is scheduling policy; S2/S3 stay Wave 2 (recovery/ops bounds, not policy optimizers); all other scheduling/expressiveness (E2/E3/S4/X2/X3/X4/X1, R1/R2) evaluate-only in Wave 3.
- Settled rulings enforced: **4** (q1–q4, §0). Return paths: **3** (`R-EVIDENCE`/`R-USER`/`R-SCOPE`, §7).
- Path: `docs/design/audit-n7-SPE42110.md` (new file; only file written).

Verify: ls docs/design/audit-n4-SPE42108.md docs/design/audit-n5-SPE42106.md docs/design/audit-n6-SPE42109.md docs/design/audit-n7-SPE42110.md && grep -c "^| W[123]-" docs/design/audit-n7-SPE42110.md && grep -c "No .*change\|No pause\|No new dep\|No STATE" docs/design/audit-n7-SPE42110.md
