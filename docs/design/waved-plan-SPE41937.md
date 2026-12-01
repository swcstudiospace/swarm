# Waved Plan — SPE-41937

Refs: SPE-41937.

Companions: `docs/design/phase-queue-SPE41932.md` (n2 queue),
n3 quality bar (web + python quality suites),
n4 FSM/graph (OmpGuard + runtime pipeline),
`docs/design/omp-reuse-SPE41935.md` (n5 reuse),
`docs/design/risks-SPE41936.md` (n6 risks),
`docs/design/tracker-link-SPE41927-41930.md` (tracker linkage),
`docs/design/PR-SLICING.md` (slice plan).

Status: design doc only. No code, no tracker writes, no gate runs.
Scope: this file only. Untouched: `.planning/*`, `web/*`, `omp/*`,
`docs/requirements.md`, all other `docs/design/*`.

Return path: `docs/design/waved-plan-SPE41937.md` (this file).

Settled rulings honoured here: q1 = roadmap order; q4 = per-phase-green-only
(a red baseline check stops only phases whose criteria depend on it);
q2 = C1 scaffold template; q3 = none-mandated (record gaps, add none).

## Wave 1 — reads done

Completed 2026-12-01, read-only:

- `.planning/ROADMAP.md` + `.planning/STATE.md` (v2.4 INCOMPLETE, current phase 8).
- `.planning/milestones/v2.4-phases/` dirs (CONTEXT / PLAN / SUMMARY / VERIFICATION per phase).
- `docs/design/phase-queue-SPE41932.md` v2.4 outstanding queue (excludes 7/10/14.1.1/14.2/14.3/14.5 as complete).
- `docs/omp-reuse.md` + `.planning/graph-module/TRACKING-CONTRACT.md` (read-only context).
- `docs/design/PR-SLICING.md` dirty-tree inventory at 970f862 (slices 1→2→3, file-disjoint).

No artifacts written in Wave 1.

## Wave 2 — n2 queue + n3 quality + n4 FSM + n5 reuse done

### n2 — queue decomposition (roadmap order)

Outstanding queue in order, each `discuss → plan → execute → verify`.
Depends column is serial: do not start next execute until current done signals land.

| # | Phase | Depends | Code |
|---|---|---|---|
| 8 | Wasmer full-core spike report | 7 | no |
| 9 | Host-native scheduler join + strangler seam | 8 | no |
| 11 | Required PyO3 extension + wheel CI | 10 | yes |
| 12 | Port units + strangler flips | 11 | yes |
| 13 | Browser deliverable + isolation headers | 12 | yes |
| 14 | Acceptance proof | 13 | no |
| 14.1 | Measured hot-path fixes + Rust redaction decision | 14 | yes |
| 14.4 | Rust scheduler runtime + default flip | 14.2 | yes |
| 14.6 | Chat-thread runtime | 14.4 | yes |
| 14.7 | OMP plugin + local MCP integration | 14 | yes |
| 15 | Audit, cleanup + ship | 14.7 | no |

Done signals per phase (from phase-queue doc §25 + §106 global rules):
artifacts on disk (CONTEXT/PLAN/SUMMARY/VERIFICATION), VERIFICATION flips
`gaps_found`/`human_needed`/INCOMPLETE → `passed` (or accepted
`pass_with_recorded_debt` with STATE + ROADMAP pointer), STATE current_phase
advances, ROADMAP Status flips with date. Disputed 2026-11-16 COMPLETE
relabels (14.4/14.7/15) are void. Python stays default until separately
approved S7 with rollback (14.4).

### n3 — quality bar

- Contract gate: `contracts/` (4) + `migrations/` (8) + `tests/test_quality_manifests.py`
  rides Slice 1 CI as the contract-path gate.
- Python suite (Slice 2): `tests/test_quality_FXA/FXD/L10–L18/L23.py` + `tests/test_creator_be.py`.
- JS/Rust suite (Slice 3): `web/quality-L21.test.mjs` (WB-02 rows),
  `web/enterprise-quality-{t5059,tbe37,te0e1,te303}.test.mjs` (API-GsdQualityGate 1.5.0
  client bind + five enterprise screens + N-1 window),
  `web/graph-engineering{,-t74c2}.test.mjs`, `web/tool-creator-t6dc4.test.mjs` (C1 scaffold example),
  `omp/test/quality-L19.test.ts` (n4 side), `crates/gsd-runtime/tests/quality_L02.rs` (n4 side),
  `web/screens/*.html` (19) + `design/tokens.json`.
- Bar: per-phase green CI on the slice HEAD (9-job set per n1) before close;
  no phase closes on `gaps_found` without explicit debt acceptance.

### n4 — FSM / graph (justified adoption)

- OmpGuard FSM: `omp/src/guard.ts` + proofs `omp/test/quality-L19.test.ts`
  (gate/orch script copies via copy-or-runner, quoted-word root, BLOCKED constants
  stable, allowed + rejected transitions with state + reason assertions).
- Runtime pipeline FSM: `crates/gsd-runtime` + proofs `crates/gsd-runtime/tests/quality_L02.rs`
  (clock/IO justified adoption, sim-clock monotonicity, merge-state transitions).
- Rule: surfaces referenced by exact symbol/table, never by role (risks R3);
  wrong-surface automation needs contract tests, not override.

### n5 — OMP reuse (scaffold-first)

- C1 now: markdown CONTEXT/PLAN/SUMMARY + STATE/ROADMAP checklist; zero imports;
  runnable example in `web/tool-creator-t6dc4.test.mjs` header.
- C2 next: lookup-or-create (`create_or_return` semantics, Graph-ID-first,
  duplicate-suppressed no-op replays) with contract tests before rollout.
- C3 last: gate wrapper pinned to existing scripts, fixed order, fail-closed `E-DEP`
  on pin rot; adds no flags, edits no pipelines (A11 owns pipelines).
- Edge constraint: TS host-extension only; zero edits to `omp/src/*`, `omp/test/*`,
  `web/src/*`, `docs/requirements.md`; no global installs / PATH / shell / service changes.

## Wave 3 — n6 risks done

From `docs/design/risks-SPE41936.md`:

- B1 (settled): roadmap order honoured, no re-sequence without HITL.
- B2 (settled): per-phase-green-only; red CI stops only dependent phases.
- B3 (open HITL): 111 staged rows at sync=Pending; Linear project/team URL + Notion
  database URL paste + Notion re-auth required; Graph-ID-first lookup, never invent URLs (V2).
- B4 (open HITL): green CI per slice HEAD + recorded debt acceptance before close/ship.
- B5 (open HITL): draft PRs only, human merges; no push/merge/delete/cleanup without
  explicit per-act order; AMB-4 milestone-goal decision gates Phase 15.
- A1 safe default: C1 scaffold applied directly. A2 safe default: q3 none-mandated,
  no new US/AC/NFR identifiers, traceability 11/11 on Tbe37 tranche.
- R1 queue drift → source is ROADMAP + STATE + phase dirs; sweeps never add phases.
- R2 thresholds misread → S1–S7 + quiet S6 (p50 < 1.00 AND p95 < 1.00), parity
  0-divergence, `gaps_found → passed` flips claimed only with the run.
- R3 unnamed FSM → exact symbol/table pinning (see n4).
- R4 OMP scope creep → docs-only slices, fakes-only tracker rows.
- R5 PR granularity + greptile-skip + credentials → file-disjoint slices, doc-noted
  skip per slice, tracker writes only on pasted URLs.

## Wave 4 — PRs in per-phase roadmap order

1. Merge order is roadmap order (§n2 table) crossed with file-disjoint slices
   (PR-SLICING 1→2→3): Slice 1 `slice/tbe37-be-contract`, Slice 2 `slice/quality-py-tests`,
   Slice 3 `slice/quality-js-rust-screens`. Keep slices file-disjoint (manifests test
   rides Slice 1 only); never re-couple into one giant PR.
2. q4 = per-phase-green-only: a red baseline check stops only phases whose criteria
   depend on it (D-R4). Do not halt the whole queue on one red check; fix only
   failures that block a queued phase.
3. Greptile: SKIP requested, doc-noted per slice. Skip applies **only on full-green
   CI** for that slice HEAD; anything less than green → HITL review instead of skip.
   Standing policy `q3 = green CI + doc-noted Greptile skip` (STATE 2026-12-01);
   PR #60/#65 precedent (merged green with skip noted).
4. Draft PRs only; human merges. No push/merge/branch-delete/cleanup without an
   explicit user order per act (B5). Phase 15 audit → AMB-4 decision → COMPLETE →
   CLEANUP (approved list only) → assess/ship; never unattended.

## Per-unit ownership

| Unit | Owner | Artifact | Done signal |
|---|---|---|---|
| n2 queue decomposition | A02 | phase-queue doc | ordered queue + per-phase verify rows landed |
| n3 quality bar | A06 | web + python quality suites | per-slice green CI, N-1 window kept |
| n4 FSM/graph | A05 | guard + runtime proofs | allowed + rejected transitions green |
| n5 reuse scaffold | A17 | C1 template + example | copy-paste scaffold + byte-identical re-render |
| n6 risks | A10 | risk register | B1–B5/A1–A2/R1–R5 recorded, HITL links named |
| n7 waved plan (this file) | A03 | this file | file present with waves + verify |
| Tracker linkage | kickoff | 111 fakes-only rows | sync=Pending until URLs pasted |
| PR slices 1→2→3 | A11/A09 | draft PRs | green CI + doc-noted Greptile skip per slice |
| Milestone audit/ship | A01 + human | Phase 15 | AMB-4 + assess done:true, explicit ship order |

## Terminal Verify list

- [ ] Wave 1 reads complete; Wave 2 (n2–n5) landed; Wave 3 (n6) landed.
- [ ] Queue runs in roadmap order 8→9→11→12→13→14→14.1→14.4→14.6→14.7→15 (q1).
- [ ] Every phase has CONTEXT/PLAN/SUMMARY/VERIFICATION on disk; VERIFICATION reads
  `passed` or accepted `pass_with_recorded_debt` with STATE + ROADMAP pointers.
- [ ] Per-phase-green-only applied (q4); red CI blocks only dependent phases.
- [ ] Greptile skip is doc-noted per slice and applies only on full-green CI, else HITL.
- [ ] Draft PRs only, file-disjoint, merge order 1→2→3; human merges; no unattended ship.
- [ ] FSM surfaces pinned by exact symbol; reuse stays inside OMP host-extension edge.
- [ ] Tracker rows fakes-only (sync=Pending); no invented URLs; no new US/AC/NFR ids.
- [ ] Frozen paths untouched: `.planning/*`, `web/src/*`, `omp/src/*`,
  `docs/requirements.md`, other `docs/design/*`; no gates/formatters/tests run by authors.
- [ ] Refs SPE-41937 present; return path is this file.

## What this slice did not do

- Zero edits to `.planning/*`, `web/*`, `omp/*`, `docs/requirements.md`, other `docs/design/*`.
- Zero gates, formatters, or test runs (orchestrator verifies).
- Zero Linear/Notion API writes; zero new US/AC/NFR identifiers.
