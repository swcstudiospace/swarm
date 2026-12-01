# Tracker Linkage Design — SPE-41927..41930 + SPE-40746..52 + Notion Autonogrammer GSD Roadmap Tracker

Status: design doc only. No code, no live tracker writes. Companion to `docs/requirements.md` (spec) and the Tracker Linkage Appendix in `docs/acceptance.md` (tables). Contract background: `.planning/graph-module/TRACKING-CONTRACT.md` is read-only context for this slice; this file stages nothing outside `docs/`.

## 1. Goal

Map 55 Linear rows (4 new-chain issues + 7 prior issues + 44 prior sub-issues) and 56 Notion mirror rows (1 Task + 11 Issues + 44 Sub-Issues) onto v2.4 phases 8, 14.4, 14.7 and 15 with every row at `sync=Pending` until the Linear project/team URL and the Notion database URL are pasted (2026-11-29 HITL ruling).

## 2. Phase to issue matrix

| v2.4 phase | Phase goal slice | New-chain issue | Prior-chain issues | Sub-issue count |
|---|---|---|---|---|
| 8 | Wasmer full-core spike report | SPE-41927 | SPE-40746 (n1 inventory), SPE-40747 | 13 |
| 14.4 | Rust scheduler runtime and default flip | SPE-41928 | SPE-40748, SPE-40749 (pools gsd-state) | 13 |
| 14.7 | OMP plugin and local MCP integration | SPE-41929 | SPE-40750, SPE-40751 | 12 |
| 15 | Audit, cleanup and ship | SPE-41930 | SPE-40752 | 6 |

New-chain rows: 4. Prior-chain rows: 7 issues + 44 sub-issues = 51. Combined Linear rows: 55. Notion mirror rows: 56. Staged total: 111 rows, 111 at sync=Pending, 0 synced.

## 3. Nesting tree (no orphans)

```text
Notion Task: Autonogrammer GSD Roadmap Tracker (Graph ut-229f932c92 for prior chain)
├── Linear SPE-41927 (Phase 8) + Notion Issue mirror
├── Linear SPE-41928 (Phase 14.4) + Notion Issue mirror
├── Linear SPE-41929 (Phase 14.7) + Notion Issue mirror
├── Linear SPE-41930 (Phase 15) + Notion Issue mirror
├── Linear SPE-40746 (Phase 8) + Notion Issue mirror
│   └── 7 Linear sub-issues + 7 Notion Sub-Issue mirrors
├── Linear SPE-40747 (Phase 8) + Notion Issue mirror
│   └── 6 Linear sub-issues + 6 Notion Sub-Issue mirrors
├── Linear SPE-40748 (Phase 14.4) + Notion Issue mirror
│   └── 7 Linear sub-issues + 7 Notion Sub-Issue mirrors
├── Linear SPE-40749 (Phase 14.4, pools gsd-state) + Notion Issue mirror
│   └── 6 Linear sub-issues + 6 Notion Sub-Issue mirrors
├── Linear SPE-40750 (Phase 14.7) + Notion Issue mirror
│   └── 6 Linear sub-issues + 6 Notion Sub-Issue mirrors
├── Linear SPE-40751 (Phase 14.7) + Notion Issue mirror
│   └── 6 Linear sub-issues + 6 Notion Sub-Issue mirrors
└── Linear SPE-40752 (Phase 15) + Notion Issue mirror
    └── 6 Linear sub-issues + 6 Notion Sub-Issue mirrors
```

Every Issue has exactly one Task parent with the same Graph ID. Every Sub-Issue has exactly one Issue parent with the same Graph ID. Sub-issue counts sum to 44 (7+6+7+6+6+6+6).

## 4. Sync state machine (fakes-only)

All 111 staged rows sit in `pending-sync`: values staged locally, not yet pushed to the live tracker. The connected session advances a row only on a confirmed write (returned URL persisted). Transition path: `zero-state` → `pending-sync` → `success`; a failed push records `degraded-sync` with `retry` and `attempt`, bounded at 3 retries, then escalates to A01. `degraded-sync` never advances to `success` without a passing re-push plus the verification checklist:

- V1 Graph-ID uniqueness scan: 1 Task per prompt, 1 Issue per graph node, 1 Sub-Issue per fill, zero duplicates; duplicates merge to the oldest row and count as `duplicate-suppressed`.
- V2 URL presence: every non-excepted Issue/Sub-Issue carries a live Linear URL resolving with HTTP 200 in the correct workspace; empty URLs persist only in `zero-state`/`pending-sync`.
- V3 PR-to-row consistency for Tasks in `success`: PR URL resolves and number/repo/branch match the row fields.
- V4 Parent-chain integrity: no dangling or cross-graph parents; undocumented orphans fail the pass.
- V5 Status agreement: tracker status agrees with STATE and PR reality (STATE > Linear); disputed COMPLETE relabels are void.

## 5. Paste-time lookup order (idempotent)

1. Paste Linear project/team URL + Notion database URL into the sync log.
2. Query by Graph ID exact match first, then by node/step key within the result set.
3. Match found: update in place (status, URLs, parent links). No match: create exactly one row with the Graph ID set at creation; Graph ID is immutable afterwards.
4. Re-running sync on the same Graph ID with byte-identical fields is a no-op counted as `duplicate-suppressed`.

## 6. What this slice did not do

- Zero Linear API writes, zero Notion API writes, zero MCP tracker calls.
- Zero rows created or moved; kickoff owns all rows cited here.
- Zero edits to `web/*`, `omp/*`, `.planning/*`; zero gates or formatters run.
- Zero new US/AC/NFR identifiers; traceability remains 11/11 on the Tbe37 tranche.
