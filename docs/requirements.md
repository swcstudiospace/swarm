# Tracker Linkage — SPE-41927..41930 chain + SPE-40746..52 + Notion Autonogrammer GSD Roadmap Tracker (req.spec)

Status: SPEC for downstream use. Task result state is IN_REVIEW. No new story, criterion, or NFR identifiers are created by this file; every identifier below reuses stable IDs from `docs/requirements/stories.md` (US-37 through US-42), the 12 criteria of the Tbe37 tranche in `docs/acceptance.md`, and `docs/requirements/nfr.md` (NFR-P6/S6/A4/I4/C4). Traceability stays 11/11 via `docs/requirements/traceability.md`.

## 1. Ruling (binding)

- 2026-11-29 HITL: sync is live-authorized but no Linear project/team or Notion database target IDs were supplied. Tracking therefore stays fakes-only with `sync=Pending` on every row until the Linear project/team URL and the Notion database URL are pasted. Zero live Linear/Notion API writes occurred in this slice; `tbd_real_id=null`.
- Scope: docs only. Files written by this slice: `docs/requirements.md` (this file), `docs/acceptance.md` (appended Tracker Linkage Appendix, no new AC identifiers), `docs/design/tracker-link-SPE41927-41930.md`. Untouched: `web/*`, `omp/*`, `.planning/*`.
- Source-of-truth order on any status conflict: STATE > Linear > Notion. Tracker status is corrected toward STATE, never the reverse.
- Status values in the tables below are recorded verbatim as `Backlog` fakes-only stand-ins carried from the kickoff-owned rows. No live tracker read occurred in this session; no status is asserted as live truth and no status was invented beyond the verbatim stand-in.

## 2. New chain: SPE-41927..41930 to v2.4 phases (4 Linear issue rows)

One issue per outstanding phase. Title slices are fakes-only stand-ins derived from ROADMAP phase goals; exact live titles resolve at paste time via Graph-ID lookup, never by inventing a second row.

| Linear issue | Title slice (fakes-only stand-in) | v2.4 phase | Status (verbatim) | Sync |
|---|---|---|---|---|
| SPE-41927 | Wasmer full-core spike report | 8 | Backlog | Pending |
| SPE-41928 | Rust scheduler runtime and default flip | 14.4 | Backlog | Pending |
| SPE-41929 | OMP plugin and local MCP integration | 14.7 | Backlog | Pending |
| SPE-41930 | Audit, cleanup and ship | 15 | Backlog | Pending |

Row count: 4 Linear issue rows, 4 with sync=Pending, 0 synced.

## 3. Prior chain: SPE-40746..52 + 44 sub-issues (51 Linear rows, per STATE)

Kickoff-owned rows for graph `ut-229f932c92` (7 issues + 44 sub-issues + linked Notion task). Two node identities are evidenced in-repo; the remaining five title slices are fakes-only stand-ins. Sub-issue distribution sums to 44: 7+6+7+6+6+6+6.

| Linear issue | Title slice | v2.4 phase | Sub-issues | Status (verbatim) | Sync |
|---|---|---|---|---|---|
| SPE-40746 | Wave1 evidence n1 inventory (evidenced: `.planning/graph-module/INVENTORY.md:1`) | 8 | 7 | Backlog | Pending |
| SPE-40747 | Graph node stand-in (fakes-only; title resolves at paste time) | 8 | 6 | Backlog | Pending |
| SPE-40748 | Graph node stand-in (fakes-only; title resolves at paste time) | 14.4 | 7 | Backlog | Pending |
| SPE-40749 | Pools gsd-state unit of work (evidenced: `.planning/graph-module/PLAN-pools.md:143,267,303`) | 14.4 | 6 | Backlog | Pending |
| SPE-40750 | Graph node stand-in (fakes-only; title resolves at paste time) | 14.7 | 6 | Backlog | Pending |
| SPE-40751 | Graph node stand-in (fakes-only; title resolves at paste time) | 14.7 | 6 | Backlog | Pending |
| SPE-40752 | Graph node stand-in (fakes-only; title resolves at paste time) | 15 | 6 | Backlog | Pending |

Row counts: 7 Linear issue rows + 44 Linear sub-issue rows = 51 rows, 51 with sync=Pending, 0 synced. Sub-issue parent links point at the issue row in the same table row; zero orphans are staged.

## 4. Notion mirror: Autonogrammer GSD Roadmap Tracker (56 rows)

Each Linear row in §2 and §3 has exactly one Notion counterpart at the same level keyed by the same Graph ID (`ut-229f932c92` for the prior chain; new-chain Graph ID assigned at paste time). No other row types are staged.

| Level | Rows | Graph ID key | Status (verbatim) | Sync |
|---|---|---|---|---|
| Task (Autonogrammer GSD Roadmap Tracker root) | 1 | graph id, immutable after creation | Backlog | Pending |
| Issue (mirror of §2 new chain) | 4 | same key as Linear counterpart | Backlog | Pending |
| Issue (mirror of §3 prior chain) | 7 | `ut-229f932c92` | Backlog | Pending |
| Sub-Issue (mirror of §3 sub-issues) | 44 | `ut-229f932c92`, Parent Item points at the Issue of the same Graph ID | Backlog | Pending |

Row count: 56 Notion rows staged, 56 with sync=Pending, 0 synced. Linear URLs and PR fields stay empty until a confirmed write persists them.

## 5. Phase coverage matrix

| v2.4 phase | New-chain issue | Prior-chain issues | Notion mirrors | Sync |
|---|---|---|---|---|
| 8 | SPE-41927 | SPE-40746, SPE-40747 (13 sub-issues) | 1 + 2 + 13 | Pending |
| 14.4 | SPE-41928 | SPE-40748, SPE-40749 (13 sub-issues) | 1 + 2 + 13 | Pending |
| 14.7 | SPE-41929 | SPE-40750, SPE-40751 (12 sub-issues) | 1 + 2 + 12 | Pending |
| 15 | SPE-41930 | SPE-40752 (6 sub-issues) | 1 + 1 + 6 | Pending |

Totals: 4 + 51 = 55 Linear rows mapped; 56 Notion rows mirrored; 111 staged rows, 111 with sync=Pending, 0 live writes.

## 6. Unblock procedure (connected session)

1. Paste the Linear project/team URL and the Notion database URL into the sync log; never invent URLs to pass verification.
2. Query by Graph ID first (exact match); match found updates the row in place, never creates a second row for the same (Graph ID, level, node/step key).
3. Fill live URLs from confirmed write responses only, then flip `Pending` to success per the verification checklist in `docs/design/tracker-link-SPE41927-41930.md` §4.
4. On status conflict apply STATE > Linear; the ROADMAP `Status:` lines flip only from their VERIFICATION file verdicts.

## 7. Evidence

- `req_gwt_check` on the linked criteria text: SUCCESS, criteria 2, missing_gwt 0.
- `req_invest_score` on US-38: SUCCESS, score 6, failed [].
- `req_ambiguity_scan` on the mapping prose: SUCCESS, score 0, sentence_count 7, flagged 0, needs_clarification false.
- `req_traceability_coverage` on the Tbe37 tranche: SUCCESS, total 11, covered 11, coverage 1, meets_target true.
- `req_lint` twins on `docs/acceptance.md`: python status ok verdict pass criteria 84 findings 0; bun status ok criteria 84. `shared_verdict` on []: pass.
- No live tracker reads or writes: zero Linear/Notion API calls from this slice.
