# Phase Queue — v2.4 Outstanding (roadmap order)

Refs: SPE-41932

Scope: ordered outstanding queue only. Sources: `.planning/ROADMAP.md`, `.planning/STATE.md`, `.planning/milestones/v2.4-phases/` dirs (read 2026-12-01). Assumption q1 = roadmap order assumed.

Excluded as complete per 2026-11-18 audit (not reordered, not re-queued): 7 (parity harness, passed), 10 (wasmtime sandbox, passed), 14.1.1 (redaction prototype, passed `65420c0`), 14.2 (CI evidence, pass_with_recorded_debt), 14.3 (read routes, pass_with_recorded_debt), 14.5 (write routes, pass_with_recorded_debt). Milestone order is unchanged (v2.4 only; v2.0–v2.3 shipped).

## Outstanding queue

| # | Phase (dir) | Milestone | Objective slice | Depends on | Code touch |
|---|---|---|---|---|---|
| 8 | Wasmer full-core spike report (`08-wasmer-full-core-spike-report/`) | v2.4 | Report-only spike: wasmer 7.5.0 pin, wasm32-wasip2 compile/stub table, host-import sizing, FS/net policy draft, O1–O3 decisions, A10 verdict | 7 | no |
| 9 | Host-native scheduler join and strangler seam (`09-host-native-scheduler-join-and-strangler-seam/`) | v2.4 | Planning-only Wave B: scheduler join + strangler seam, no behavior code; seam is library-only, no entrypoint calls it | 8 | no |
| 11 | Required PyO3 extension and wheel CI (`11-required-pyo3-extension-and-wheel-ci/`) | v2.4 | Required extension (abi3-py312, Linux x86_64): bind gsd-codes / gsd-failure / gsd-route `orch_status` wire; `wheel.yml` CI; Python oracles kept | 10 | yes |
| 12 | Port units and strangler flips (`12-port-units-and-strangler-flips/`) | v2.4 | Port deferred units (U5.5 failover, idempotency keys, join semantics, sandbox variant) + strangler flips per route; WIT component is the single guest boundary (GA1) | 11 | yes |
| 13 | Browser deliverable with isolation headers (`13-browser-deliverable-with-isolation-headers/`) | v2.4 | Browser runtime via `jco transpile` of the same WIT component; COOP/COEP headers; SharedArrayBuffer path + non-isolated fallback reporting mode | 12 | yes |
| 14 | Acceptance proof (`14-acceptance-proof/`) | v2.4 | Parity acceptance across every route vs Python truth on same snapshot; fault suite + budget record re-run; quiet-host A2 record (D1) | 13 | no |
| 14.1 | Measured hot-path fixes and Rust redaction decision (`14.1-measured-hot-path-fixes-and-rust-redaction-decision/`) | v2.4 | Behaviour-preserving Python hot-path fixes (U1 manifest cache, U2 atomic temp names, U3 `swarm_dir` fast path, U4 opt-in WAL `SWARM_TASKSTORE_WAL=1`); Rust redaction decision D-P8 | 14 | yes |
| 14.4 | Rust scheduler runtime and default flip (`14.4-rust-scheduler-runtime-and-default-flip/`) | v2.4 | Multithreaded Rust job runtime selectable by `swarm_run`; parity on `tests/test_scheduler_continuous.py` unchanged on both engines; S1–S7 + quiet S6 (p50 < 1.00 AND p95 < 1.00) + explicit S7 approval; Python stays default until flip | 14.2 | yes |
| 14.6 | Chat-thread runtime (`14.6-chat-thread-runtime/`) | v2.4 | ChatPool facade over gsd-pool + gsd-governor: fairness, per-thread FIFO, bounded queues + typed full-queue error, idempotent resubmission, cooperative cancellation, shutdown report, Python bindings (6 plans 14.6-01…06) | 14.4 (14.4-02 for plan 05) | yes |
| 14.7 | OMP plugin and local MCP integration (`14.7-omp-plugin-and-local-mcp-integration/`) | v2.4 | OMP plugin registration + local MCP stdio; harness / protocol parity / read-only / real-host matrix (14.7-01) and integration layers (14.7-02); AC-14.7-01…18 | 14 | yes |
| 15 | Audit, cleanup and ship (`15-audit-cleanup-and-ship/`) | v2.4 | Milestone audit → AMB-4 decision → COMPLETE → CLEANUP (approved list only) → assess/ship; needs explicit user confirmation; not run unattended | 14.7 | no |

## Per-phase discuss → plan → execute → verify + done signals

Repeat per phase in queue order. Each phase depends on the one before (column above); do not start the next phase's execute until the current phase's done signals land.

### 8 — Wasmer full-core spike report
- Discuss → `08-CONTEXT.md` (Wasmer full core, wasm32-wasip2, wasmer 7.5.0, report-only `/tmp/gsd-wasmer-spike`, O1–O3 open, A10 scope).
- Plan → `08-PLAN.md` (7 units: spike host/guest, report parts, orchestrator builds + compile/stub table, integrate `plan/wasmer-spike.md`, A10 review).
- Execute → `08-SUMMARY.md` + report `plan/wasmer-spike.md` (committed alone; no spike code in repo).
- Verify → `08-VERIFICATION.md` status `gaps_found` → must reach `passed` (currently NOT MET: A10 approval of E-01…E-16, full-core measurement, A03 approval of D-P3-1/WASI version).
- Done signals (STATE/ROADMAP diff): `STATE.md` current_phase advances past 8; `ROADMAP.md` Phase 8 `Status:` flips `gaps_found` → `passed` with date + `Plans: - [x] 08-PLAN.md`.

### 9 — Host-native scheduler join and strangler seam
- Discuss → `09-CONTEXT.md` (backfilled; Wave B `plan/execution-waves.md:140-296`).
- Plan → `09-PLAN.md` (planning only, no source/test edits; unit rows + GAP-01 contracts).
- Execute → `09-SUMMARY.md` (+ `09-GAP-01-SUMMARY.md`, `09-GAP-01-CONTRACTS.md`, `09-GAP-01-EVIDENCE.md`); no entrypoint may call the seam at phase tip.
- Verify → `09-VERIFICATION.md` status `gaps_found` → must reach `passed` (currently 21 MET / 6 PARTIAL / 10 NOT MET / 2 NOT RUN of 39; needs GSD_ENGINE read in production paths or recorded debt).
- Done signals: `STATE.md` current_phase advances past 9; `ROADMAP.md` Phase 9 `Status:` flips `gaps_found` → `passed` with close date.

### 11 — Required PyO3 extension and wheel CI
- Discuss → `11-CONTEXT.md` (surface = bind what has Rust code; purity = inject env/clock/key I/O; U1–U5).
- Plan → `11-PLAN.md` + `11-GAP-01-PLAN.md` / `11-GAP-02-PLAN.md` (U1…U5).
- Execute → `11-SUMMARY.md` + `11-GAP-02-EVIDENCE.md` (crate tests, import gates, mypy strict over 91 files, stubtest, parity 4/4, threads green).
- Verify → `11-VERIFICATION.md` status `human_needed` (26/35, 2026-11-28 refresh) → must reach `passed`; open rows are external: first `wheel.yml` GitHub run (+ row 19 run), required-check settings (28/34), U5 quiet-host ruling (35), row 12 isolation.
- Done signals: `STATE.md` records U5 + wheel run closure; `ROADMAP.md` Phase 11 `Status:` flips `human_needed` → `passed` and plan checkbox stays `[x]`.

### 12 — Port units and strangler flips
- Discuss → `12-CONTEXT.md` (deferred scope; GA1 WIT boundary supersedes 13-PLAN ABI assumption).
- Plan → `12-PLAN.md` (10 units in 5 waves) + `12-GAP-01-PLAN.md`.
- Execute → `12-SUMMARY.md` (+ `12-REVIEW.md`); debt item U12.2-4 (replay-after-failover) recorded.
- Verify → `12-VERIFICATION.md` status `gaps_found` → must reach `passed` or `pass_with_recorded_debt` with U12.2-4 disposition accepted.
- Done signals: `STATE.md` records unit wave closure; `ROADMAP.md` Phase 12 `Status:` flips `gaps_found` → closed status with debt pointer.

### 13 — Browser deliverable with isolation headers
- Discuss → `13-CONTEXT.md` (D-WEB-0 kept in v2.4; jco transpile; four imports; shared limits; supersedes `13-PLAN.superseded.md`).
- Plan → `13-PLAN.md` (replanned 2026-10-25; 4 units in 4 waves U-WEB-0…3).
- Execute → `13-SUMMARY.md` (verified in Chrome 153 per record).
- Verify → `13-VERIFICATION.md` status `gaps_found` → must reach `passed` (currently open: loader depth 128 not 32, 100 kB cap not in browser, browser gate not run in verification).
- Done signals: `STATE.md` records depth/cap fixes + browser gate run; `ROADMAP.md` Phase 13 `Status:` flips `gaps_found` → `passed`.

### 14 — Acceptance proof
- Discuss → `14-CONTEXT.md` (scope confirmed 2026-10-25; parity per route, fault suite, budget record, A2 quiet record).
- Plan → `14-PLAN.md` (+ `14-GAP-01-PLAN.md`).
- Execute → `14-SUMMARY.md` (faults 4 passed, budget 1 passed, parity 11/11; flaky `test_pathological_markup_stays_fast` passes alone, D1 contended A2 record).
- Verify → `14-VERIFICATION.md` status `gaps_found` → must reach `passed` (only quiet-host A2 record open under D1).
- Done signals: `STATE.md` records A2 disposition; `ROADMAP.md` Phase 14 `Status:` flips `gaps_found` → `passed`/accepted with D1 pointer.

### 14.1 — Measured hot-path fixes and Rust redaction decision
- Discuss → `14.1-CONTEXT.md` (criteria 1–6; D-P8 redaction owed reconfirmation; D-P11 WAL opt-in).
- Plan → `14.1-PLAN.md` (+ `14.1-GAP-01-PLAN.md`; U1–U4 disjoint files, parallel).
- Execute → `14.1-SUMMARY.md` (full Python suite 17,379 / 0 failed at the time; scheduler dry run 1.84x wall, `get_agent` 98x).
- Verify → `14.1-VERIFICATION.md` status `gaps_found` (convention: criteria met, debt open) → close by accepting D-P11 (WAL opt-in) and D-P14 (generated vectors) as recorded debt.
- Done signals: `STATE.md` records D-P8/D-P11 disposition; `ROADMAP.md` Phase 14.1 `Status:` stays `gaps_found (criteria met, debt open)` with SUMMARY/VERIFICATION pointers — no code left uncommitted for this phase.

### 14.4 — Rust scheduler runtime and default flip
- Discuss → `14.4-CONTEXT.md` (Cell + finite trusted ALL-destruction, 2026-11-08 reopen with review gates; S1–S7; strict D-P21 p50 AND p95 < 1.00; Python default; no flip without S7).
- Plan → `14.4-PLAN.md` + `14.4-02…21-PLAN.md` (held: R2 delta over immutable R1 `85c65f63…`; new producers 14.4-20 core + 14.4-21 binding have NO matching SUMMARY yet).
- Execute → `14.4-SUMMARY.md` (+ `14.4-02-SUMMARY.md`, `14.4-04-SUMMARY.md`, …) ONLY after: parent installs revised DRAFT, refreshes probes/inventory, and BOTH independent strict A09 + A10 rechecks go green (A10 alone cannot release code).
- Verify → `14.4-VERIFICATION.md` stays `gaps_found` / INCOMPLETE (held) until: local S5 green → scoped feature-push CI (actual Omega CI) → quiet S6 (both p50 AND p95 < 1.00) → separately approved S7 with rollback. The 2026-11-16 COMPLETE relabel is disputed and must not be used.
- Done signals: `STATE.md` + POSTRUN ledger (`Tgsdr*`/`Tcoopplan`) record R2 green + S5/S6/S7 evidence; `ROADMAP.md` Phase 14.4 `Status:` flips `gaps_found / INCOMPLETE (held)` → `passed`, and `Plans: - [ ] 14.4-PLAN.md` flips to `[x]` with close date.

### 14.6 — Chat-thread runtime
- Discuss → `14.6-CONTEXT.md` + `14.6-RESEARCH.md` (D-1…D-8; Option A facade; teardown park-error limit recorded).
- Plan → `14.6-01…06-PLAN.md` (+ `14.6-GAP-01-PLAN.md`; waves 1–6).
- Execute → `14.6-01…06-SUMMARY.md` (all six gated through round 3; local commits `4906f6e…38ecb19`, not pushed).
- Verify → `14.6-VERIFICATION.md` status `gaps_found` (GE-1 `cargo test --workspace` open by user choice) → must reach `passed` or accepted `pass_with_recorded_debt` with GE-1 disposition.
- Done signals: `STATE.md` records GE-1 disposition + push state; `ROADMAP.md` Phase 14.6 `Status:` flips `gaps_found` → closed status with GE-1 pointer.

### 14.7 — OMP plugin and local MCP integration
- Discuss → `14.7-CONTEXT.md` (AC-14.7-01…18 observable obligations; contract research + independent review required; not VALIDATED).
- Plan → `14.7-01-PLAN.md` (harness/parity/read-only/matrix, wave 0) + `14.7-02-PLAN.md` (registration, stdio, integration layers) + `14.7-CONTRACT.md` / `14.7-RESEARCH.md`.
- Execute → `evidence/` matrix outputs + `wave0-gate-evidence.md` (+ `14.7-VALIDATION.md`).
- Verify → `14.7-VERIFICATION.md` status `gaps_found` (0/18 met, 5 partial, 13 unmet at 2026-11-17; AC-14.7-01 NOT PASSED) → must reach `passed`; the 2026-11-16 COMPLETE mark is disputed and must not be used.
- Done signals: `STATE.md` records AC-14.7-01…18 closure; `ROADMAP.md` Phase 14.7 `Status:` gains a dated `VERIFICATION.md` pointer and flips `gaps_found` → `passed`.

### 15 — Audit, cleanup and ship
- Discuss → `15-CONTEXT.md` (audit-first; ship/cleanup need explicit confirmation; not unattended).
- Plan → `15-PLAN.md` (open checkbox; audit → AMB-4 decision → COMPLETE → CLEANUP → assess).
- Execute → `15-SUMMARY.md` ONLY after the AMB-4 (milestone goal coverage) user decision; cleanup deletes only the approved list; no PR/push/merge without explicit ship approval.
- Verify → `15-VERIFICATION.md` status `gaps_found` / NOT CLOSED (`done: false`, 2026-11-18 re-run) → must reach `passed` with `done: true` after audit + full verification run.
- Done signals: `STATE.md` milestone flips AUDITED → COMPLETE; `ROADMAP.md` Phase 15 `Status:` flips `INCOMPLETE, blocked before audit` → `passed` with audit + assess pointers, and `Plans: - [ ] 15-PLAN.md` flips to `[x]`.

## Global done rules (apply to every row above)

1. A step is done only when its artifacts are on disk: CONTEXT (discuss), PLAN (plan), SUMMARY (execute), VERIFICATION (verify).
2. No phase is closed while its VERIFICATION reads `gaps_found`/`human_needed`/INCOMPLETE unless the listed debt is explicitly accepted in STATE + ROADMAP with a pointer.
3. Disputed COMPLETE relabels (14.4, 14.7, 15 on 2026-11-16) are not evidence; the audit trail (`gaps_found` preserved) governs.
4. Ship stays blocked until actual acceptance + assess return done; Python remains default until a separately approved flip with rollback.
