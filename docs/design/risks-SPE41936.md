# Risk Register — n6 Goal Risks (SPE-41936)

Refs: SPE-41936. Companion to `docs/design/phase-queue-SPE41932.md` (queue),
`docs/design/tracker-link-SPE41927-41930.md` (tracker linkage),
`docs/design/omp-reuse-SPE41935.md` (q2 scaffold pick), `docs/design/PR-SLICING.md`
(slice plan), and the `.planning/STATE.md` blocker record (read 2026-12-01, not edited).

Status: design doc only. No code, no tracker writes, no gate runs.
Scope: this file only. Untouched: `.planning/*`, `web/*`, `omp/*`,
`docs/requirements.md`, `docs/acceptance.md`.

Return path: `docs/design/risks-SPE41936.md` (this file).

## 1. Blocker vs assumption table

HITL blockers need a human answer or human action; safe defaults apply without one.
`q1`/`q4` below are recorded as **settled** (blocker only in the sense that the
settled ruling must be honoured, not re-asked). Open HITL blockers are B3–B5.

| ID | Class | Item | Disposition | Unblock condition |
|----|-------|------|-------------|-------------------|
| B1 | HITL blocker (settled) | q1 roadmap order | Settled: outstanding queue runs in roadmap order (phase-queue doc assumption q1 = roadmap order; STATE 2026-11-29 frozen queue lists 08/09/11/12/13/14/14.1/14.4/14.6/14.7/15 in roadmap order) | Honour order; do not re-sequence without a new HITL ruling |
| B2 | HITL blocker (settled) | q4 per-phase-green-only | Settled: a red baseline check stops only the phases whose criteria depend on it (2026-10-22 gsd-autonomous clarification; D-R4 restates: fix only failures that block a queued phase) | Apply per-phase gating; do not halt the whole queue on one red check |
| B3 | HITL blocker (open) | Fakes-only tracker URLs pending | 111 staged rows at sync=Pending; 2026-11-29 HITL: stays fakes-only until Linear project/team URL + Notion database URL are pasted; one later lane synced Linear via direct API (stored creds) while Notion 401s (token revoked/uninstalled) | Human pastes both URLs (and re-authenticates Notion); sync then follows paste-time lookup order, Graph-ID first |
| B4 | HITL blocker (open) | Red CI | Ship/merge blocked until actual acceptance + assess return done; per-phase green required before close (global done rules: no phase closes on `gaps_found`/INCOMPLETE without explicit debt acceptance in STATE + ROADMAP) | Green CI on the slice HEAD (9-job set per n1) + recorded debt acceptance where applicable |
| B5 | HITL blocker (open) | Destructive acts (push/merge/delete/cleanup) | No PR/push/merge without explicit ship approval; Phase 15 cleanup deletes only the approved list; disputed 2026-11-16 COMPLETE relabels (14.4/14.7/15) are void | Explicit user order per act (merge, branch delete, cleanup list, AMB-4 milestone-goal decision) |
| A1 | Safe default | q2 scaffold template | C1 scaffold (omp-reuse doc §1): markdown-only CONTEXT/PLAN/SUMMARY + STATE/ROADMAP checklist; lowest compat risk; runnable example in `web/tool-creator-t6dc4.test.mjs` header | None — apply directly |
| A2 | Safe default | q3 none-mandated | Record tool gaps and add none (2026-10-22 clarification); no new US/AC/NFR identifiers in tracker/design slices; traceability stays 11/11 on the Tbe37 tranche | None — apply directly |

## 2. Risk register (5 areas)

### R1 — Undiscovered milestones / queue drift

- Risk: a milestone outside v2.4 (or a shipped v2.0–v2.3 item) is mistaken for
  outstanding, or a new phase is invented mid-queue.
- Evidence: phase-queue doc excludes 7/10/14.1.1/14.2/14.3/14.5 as complete per
  2026-11-18 audit; STATE frozen queue (2026-11-29) agrees with ROADMAP (no stale
  entries); re-plan pass resolved its blocking q1 from ROADMAP (v2.4 only in progress).
- Mitigation: queue source is ROADMAP + STATE + milestone phase dirs only;
  sweeps never add phases (user adds them); disputed COMPLETE relabels are not evidence.
- HITL link: B1 (roadmap order), B5 (AMB-4 goal-coverage decision gates Phase 15).

### R2 — Coverage / perf / review thresholds misread as met

- Risk: S1–S7 + quiet S6 (p50 < 1.00 AND p95 < 1.00) for Phase 14.4, parity
  0-divergence harnesses, or `gaps_found → passed` flips are claimed without the run.
- Evidence: phase-queue done rules — artifacts on disk per step; VERIFICATION must read
  `passed`; 14.4 stays `gaps_found`/INCOMPLETE until local S5 green → scoped CI →
  quiet S6 (both bands) → separately approved S7 with rollback; Python stays default
  until the flip; Phase 13 open items (loader depth, 100 kB cap, browser gate run).
- Mitigation: per-phase-green-only (B2); red CI (B4) blocks ship; S7 approval is a
  separate human act (B5).
- Safe-default link: none — thresholds are never defaulted past.

### R3 — Unnamed FSM / graph plugin surfaces

- Risk: FSM owners (TaskState/lifecycle, sched-core/scheduler state) and graph lane
  (A01/orchestrate, planner waves/cycle, Kahn/dispatch_batch, `create_or_return`
  idempotency, backoff retry) are referenced by role instead of exact symbol/table,
  so a reuse helper pins the wrong contract.
- Evidence: omp-reuse C2 (lookup-or-create) is explicitly deferred behind C1 until
  the template proves the field set; C2 failure mode is duplicate rows if the dedup
  key drifts; STATE wave notes dispatch FsmScout + GraphScout for exact surfaces.
- Mitigation: scaffold-first order (A1): C1 now, C2 next with contract tests,
  C3 gate wrapper last with fail-closed `E-DEP` on pin rot.
- HITL link: none — discovery is read-only; wrong-surface automation needs contract
  tests, not a human override.

### R4 — OMP scope creep (host-extension boundary)

- Risk: work drifts past the OMP edge constraint (TS host-extension; no global
  installs, no PATH/shell/service changes) into `omp/src/*`, `omp/test/*`,
  `web/src/*`, pipelines, or live tracker writes.
- Evidence: omp-reuse slice contract — zero edits to `omp/src/*`, `omp/test/*`,
  `web/src/*`, `docs/requirements.md`; pipelines owned by A11; fakes-only standing
  for tracker rows (B3).
- Mitigation: docs-only slices; C3 wrapper adds no flags and edits no pipelines;
  q3 none-mandated (A2) blocks scope add-ons.
- HITL link: B5 — anything crossing the boundary (install, service, pipeline edit,
  live write) needs an explicit order.

### R5 — PR granularity + greptile-skip + Linear/Notion credentials

- Risk: (a) one giant PR re-couples file-disjoint slices; (b) Greptile skip is
  misread as review waived rather than review deferred with a noted skip;
  (c) Linear/Notion writes run on stale or revoked credentials.
- Evidence: PR-SLICING pins 3 file-disjoint slices (merge order 1→2→3) with per-slice
  CI; standing policy `q3 = green CI + doc-noted Greptile skip` (STATE 2026-12-01);
  PR #60/#65 merged green with Greptile skip noted; Notion token 401s
  (revoked/uninstalled), refresh grant still valid; no `.mcp.json` speculation.
- Mitigation: keep slices file-disjoint (manifests test rides Slice 1 only);
  every skip is doc-noted per slice; tracker writes only on pasted URLs (B3) with
  Graph-ID-first lookup and `duplicate-suppressed` no-op replays; never invent URLs
  to pass verification (V2).
- HITL link: B3 (URLs + Notion re-auth), B4 (green CI per slice), B5 (human merges;
  draft PRs only).

## 3. What this slice did not do

- Zero edits to `.planning/*`, `web/*`, `omp/*`, `docs/requirements.md`, `docs/acceptance.md`.
- Zero gates, formatters, or test runs (orchestrator verifies).
- Zero Linear/Notion API writes; zero new US/AC/NFR identifiers.
