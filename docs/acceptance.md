# Acceptance Criteria — T3742-req

AC-1 story: US-1 Given a dirty tree with 5 untracked quality test files When the recovery inventory runs Then 5 files have a verdict recorded with 0 lost automated: true check: file-inventory
AC-2 story: US-1 Given recovered tests in versioned paths When the versioned test run executes Then exit code 0 for 1 run automated: true check: test-run
AC-3 story: US-2 Given 8 outstanding phases When Linear is listed Then 8 issues exist with 0 duplicate titles automated: true check: tracker-list
AC-4 story: US-2 Given each Linear issue When sub-issues are read Then 1 parent link exists per issue automated: true check: tracker-list
AC-5 story: US-3 Given the scheduler phase gate When the parity harness runs Then 0 divergence cases exist automated: true check: parity-harness
AC-6 story: US-3 Given a flip request When the default engine is read Then engine=python with 1 approval record required automated: true check: config-read
AC-7 story: US-4 Given the GE-1 full workspace run When the suite completes Then 0 failures exist automated: true check: test-run
AC-8 story: US-4 Given cargo test workspace When suites are counted Then 0 failed suites exist automated: true check: test-run
AC-9 story: US-5 Given the real-host matrix When it is recorded Then 1 passed verdict exists automated: true check: matrix-record
AC-10 story: US-5 Given the phase 14.7 audit When item 14.7-01 is checked Then verdict=passed with count 1 automated: true check: audit-record
AC-11 story: US-6 Given the sweep scope When pattern checks run Then 0 high-severity findings remain automated: true check: lint-scan
AC-12 story: US-6 Given sweep completion When the report is read Then 100 percent of in-scope paths have verdicts automated: true check: sweep-report
AC-13 story: US-7 Given ship assess When it runs Then 1 done verdict exists automated: true check: ship-assess
AC-14 story: US-7 Given the cleanup list When it is confirmed Then 1 explicit approval record exists automated: true check: approval-record
AC-15 story: US-8 Given a pull request to main When CI is checked Then 1 all-green verdict exists automated: true check: ci-gate
AC-16 story: US-8 Given a merged pull request When the default engine is read Then engine=python remains for 1 merge automated: true check: config-read

# Acceptance Criteria — T2484-req

AC-17 story: US-9 Given 394 principal entries in the live register When the inventory document is read Then 394 rows exist with 0 missing owners automated: true check: file-inventory
AC-18 story: US-9 Given 394 rows with native-coverage marks When the coverage audit sums the marks Then 18 native symbols and 376 gaps remain counted automated: true check: coverage-audit
AC-19 story: US-10 Given 7 shared error codes on the wire When a refusal case is requested in either engine Then 1 identical code string returns with exit code 0 automated: true check: parity-harness
AC-20 story: US-10 Given 20 retry samples per engine When timing is sampled Then median delay differs by 0 ms with 0 divergences automated: true check: parity-harness
AC-21 story: US-11 Given 100 secret-span cases in the parity corpus When redaction runs in either engine Then 0 leaks occur and 100 span lists match exactly automated: true check: parity-harness
AC-22 story: US-11 Given 2 owners contending for 1 claim When both owners request acquisition Then 1 grant exists with 0 partial grants and 1 refusal automated: true check: parity-harness
AC-23 story: US-12 Given a cap of 30 pooled workers When a 31st worker is requested Then 0 extra spawns occur and 1 E-CAPACITY refusal returns automated: true check: capacity-record
AC-24 story: US-12 Given a diamond graph with 10 nodes and 12 edges When the front order is computed Then first node is start, last node completes after 9 predecessors with 0 violations automated: true check: order-record
AC-25 story: US-13 Given 1 dispatch request awaiting acceptance When dispatch returns Then 1 acceptance record exists with 0 completions observed at return automated: true check: dispatch-record
AC-26 story: US-13 Given 1 accepted dispatch When the wait call completes Then 1 completion record exists for 1 task with exit code 0 automated: true check: dispatch-record
AC-27 story: US-14 Given 30 principal packs with 1 golden input each When each pack runs in either engine Then 0 divergence cases exist across 30 runs automated: true check: parity-harness
AC-28 story: US-14 Given the default engine setting When the setting is read Then engine=python remains for 1 merge with 0 flips automated: true check: config-read
AC-29 story: US-15 Given 25 shared entries with 1 golden input each When each entry runs in either engine Then 0 divergence cases exist across 25 runs automated: true check: parity-harness
AC-30 story: US-15 Given a stale native build lacking 1 symbol When a stale-extension case runs Then 1 warning per reason exists with 0 failures and Python answers the call automated: true check: fallback-record
AC-31 story: US-16 Given an unknown runtime name beyond claude, grok, omp When session dispatch is requested Then exit code 2 with 1 E-INPUT refusal exists and 0 spawns occur automated: true check: adapter-record
AC-32 story: US-16 Given 1 envelope with 1 correlation id and 1 task id When the envelope round-trips through either engine Then 1 correlation id and 1 task id return unchanged automated: true check: envelope-record
AC-33 story: US-17 Given the full workspace tree When formatting, lint and type checks run Then 0 findings remain and exit code 0 returns automated: true check: lint-scan
AC-34 story: US-17 Given 18 native symbols in the runtime module When stub checks run Then 18 stub entries match with 0 missing and exit code 0 returns automated: true check: stubtest-record
AC-35 story: US-18 Given the runtime module when present When its public names are listed Then 18 names match the stub file with 0 mismatches automated: true check: stubtest-record
AC-36 story: US-18 Given SWARM_PURE_PYTHON=1 in the environment When the package import runs Then import succeeds with 1 module loaded and 0 ImportError events automated: true check: import-record
AC-37 story: US-19 Given 1 merge to the main branch When promotion evidence is checked Then 1 signed envelope record exists with 0 unsigned merges automated: true check: approval-record
AC-38 story: US-19 Given GSD_ENGINE=python set for rollback When the selector resolves 1 call Then Python answers within 1 resolution step with 0 data loss events automated: true check: rollback-record

# Acceptance Criteria — T74c2-req

AC-39 story: US-20 Given 1 large assignment with 10 subtasks and 12 predecessor links When validation runs Then 10 subtasks have explicit predecessors with 0 cycles and 0 dangling links automated: true check: graph-validation
AC-40 story: US-20 Given 1 graph with 5 nodes and 4 links When ready order is computed Then 1 start node exists and 0 violations remain automated: true check: order-record
AC-41 story: US-21 Given 394 principal entries with 18 bound symbols When binding inventory is read Then 18 bound entries and 376 gaps remain counted with 0 uncounted entries automated: true check: coverage-audit
AC-42 story: US-21 Given 30 agents each with individual and shared capabilities When coverage is summed Then 30 agents have 1 inventory row each with 0 missing agents automated: true check: coverage-audit
AC-43 story: US-22 Given 376 Python-only entries When each entry runs in either engine Then 0 divergence cases exist across 376 runs automated: true check: parity-harness
AC-44 story: US-22 Given 10 retry samples per engine When timing is sampled Then median delay differs by 0 ms with 0 divergences automated: true check: parity-harness
AC-45 story: US-23 Given 1 ultrathink orchestrate request When handling completes Then 1 task record and 1 plan record and 1 result record exist automated: true check: dispatch-record
AC-46 story: US-23 Given 1 completed Omp run When artifacts are read Then 3 records exist for 1 correlation id with 0 missing records automated: true check: envelope-record
AC-47 story: US-24 Given 22 crates When formatting and lint checks run Then 0 findings remain across 22 crates with exit code 0 automated: true check: lint-scan
AC-48 story: US-24 Given 1 upgrade When quality checks run on 2 languages Then 0 findings remain in each language with exit code 0 automated: true check: lint-scan

# Acceptance Criteria — Tb26b-req

AC-49 story: US-25 Given 12 outstanding milestone phases When the mirror list is read Then 12 Linear issues exist with 0 duplicate titles automated: true check: tracker-list
AC-50 story: US-25 Given 12 Linear issues When Notion program pages are read Then 12 Notion pages exist with 1 link per issue and 0 missing links automated: true check: tracker-list
AC-51 story: US-26 Given 12 phase sub-issues When parent links are read Then 12 parent links exist with 0 orphaned sub-issues automated: true check: tracker-list
AC-52 story: US-26 Given 1 parent issue with 1 sub-issue When link direction is read Then 1 parent link points to 1 parent with 0 reversed links automated: true check: tracker-list
AC-53 story: US-27 Given 1 locked manifest set When fetch and build checks run with locked mode Then exit code 0 returns with 0 lock drift findings automated: true check: build-record
AC-54 story: US-27 Given 1 merge to the main branch When dependency deny checks run Then 0 high-severity findings remain with 1 deny verdict recorded automated: true check: ci-gate
AC-55 story: US-28 Given 1 merge to the main branch When pattern checks run over in-scope paths Then 0 high-severity violations remain with exit code 0 automated: true check: lint-scan
AC-56 story: US-28 Given 1 promotion request When violation count is read Then promotion is refused with 1 refusal record and 0 promotions recorded while violations remain automated: true check: approval-record
AC-57 story: US-29 Given 1 orch_status call at run start When status is read Then 4 ready tasks exist with 0 stalled tasks present automated: true check: scheduler-record
AC-58 story: US-29 Given 1 completed task When status is read Then 1 slot reports idle with 0 tasks lost automated: true check: scheduler-record
AC-59 story: US-30 Given 30 workers active When 1 completion is recorded Then 29 workers remain active with 0 spawns beyond 30 automated: true check: capacity-record
AC-60 story: US-30 Given 1 graph with 8 nodes and 7 predecessor links When ready order is recomputed after 1 completion Then 1 start node exists with 0 violations remaining automated: true check: order-record

# Acceptance Criteria — T6dc4-req

AC-61 story: US-31 Given 1 missing-capability request from 1 of 30 agents When the creator records the request Then 1 verdict record exists with 0 lost requests automated: true check: creator-record
AC-62 story: US-31 Given 30 agents with 1 session record each When reachability is read Then 30 creator entries exist with 0 missing agents automated: true check: creator-record
AC-63 story: US-32 Given 10 session records with 0 matching tools When gap listing runs Then 10 gap records exist with 0 uncounted gaps automated: true check: gap-record
AC-64 story: US-32 Given 1 gap record with 1 session link When the link is read Then 1 session link points to 1 gap with 0 dangling links automated: true check: gap-record
AC-65 story: US-33 Given 1 new capability with 1 owner When registration runs Then 1 register row exists with 1 test record and 0 missing owners automated: true check: register-record
AC-66 story: US-33 Given 1 register row for 1 new capability When inventory is read Then 1 register row exists with 0 duplicate rows automated: true check: coverage-audit
AC-67 story: US-34 Given 1 session pattern affecting 1 existing capability When revision runs Then 0 regressions exist with 1 improvement record automated: true check: improvement-record
AC-68 story: US-34 Given 1 revised capability When parity runs Then 0 divergence cases exist across 1 run automated: true check: parity-harness
AC-69 story: US-35 Given 1 domain with 0 specialists When creation runs Then 1 new agent exists with 1 owner record and 1 capability set automated: true check: specialist-record
AC-70 story: US-35 Given 30 active workers When 1 new agent starts Then 30 workers remain active with 0 spawns beyond 30 automated: true check: capacity-record
AC-71 story: US-36 Given 1 creator run with 1 high-severity finding When promotion is requested Then promotion is refused with 1 refusal record and 0 promotions recorded automated: true check: approval-record
AC-72 story: US-36 Given 1 merge to the main branch When pattern checks run over in-scope paths Then 0 high-severity violations remain with exit code 0 automated: true check: lint-scan
# Acceptance Criteria — T5059-req

AC-73 story: US-37 Given 1 codebase in scope When the pattern catalog is read Then 1 catalog entry exists with 1 owner and 1 review record automated: true check: catalog-record
AC-74 story: US-37 Given 1 catalog entry with 1 owner When conformance is checked Then 0 high-severity violations remain across 1 scan automated: true check: lint-scan
AC-75 story: US-38 Given 12 outstanding GSD phases When the sync list is read Then 12 Linear issues exist with 0 duplicate titles automated: true check: tracker-list
AC-76 story: US-38 Given 12 Linear issues with 1 Notion page each When sub-issues are read Then 12 sub-issues exist with 0 orphaned sub-issues automated: true check: tracker-list
AC-77 story: US-39 Given 1 graph with 10 nodes and 12 predecessor links When ready order is computed Then 1 start node exists with 0 violations automated: true check: order-record
AC-78 story: US-39 Given 1 running assignment with 30 workers When status is read Then 0 stalled tasks remain unreported and 30 workers remain active automated: true check: scheduler-record
AC-79 story: US-40 Given 30 agents with 1 shared shelf When shelf search runs for 1 capability Then 1 catalog row exists with 0 duplicate rows automated: true check: coverage-audit
AC-80 story: US-40 Given 1 capability with 1 approved tool When reuse is requested Then 1 reuse record exists with 0 duplicate requests automated: true check: reuse-record
AC-81 story: US-41 Given 10 session records with 0 matching tools When gap capture runs Then 10 proposals exist with 0 uncounted gaps automated: true check: gap-record
AC-82 story: US-41 Given 1 proposal with 1 session link When the link is read Then 1 proposal points to 1 session with 0 dangling links automated: true check: gap-record
AC-83 story: US-42 Given 1 proposed tool with 1 high-severity finding When promotion is requested Then promotion is refused with 1 refusal record and 0 promotions recorded automated: true check: approval-record
AC-84 story: US-42 Given 1 proposed tool with 0 high-severity findings When approval completes Then 1 approval record exists with 1 test record automated: true check: approval-record

# Tracker Linkage Appendix — SPE-41927..41930 + SPE-40746..52 + Notion Autonogrammer GSD Roadmap Tracker

Standing: 2026-11-29 HITL ruling keeps every row at sync=Pending until the Linear project/team URL and the Notion database URL are pasted. Zero live Linear/Notion API writes occurred. Status values are verbatim Backlog fakes-only stand-ins; no status is asserted as live truth. Full mapping lives in docs/requirements.md §2-§5 and docs/design/tracker-link-SPE41927-41930.md. No new story or criterion identifiers are added by this appendix; traceability stays 11/11 on the Tbe37 tranche with 84 criteria in this file.

## New chain (4 Linear issue rows)

| Linear issue | Title slice (fakes-only stand-in) | v2.4 phase | Status (verbatim) | Sync |
|---|---|---|---|---|
| SPE-41927 | Wasmer full-core spike report | 8 | Backlog | Pending |
| SPE-41928 | Rust scheduler runtime and default flip | 14.4 | Backlog | Pending |
| SPE-41929 | OMP plugin and local MCP integration | 14.7 | Backlog | Pending |
| SPE-41930 | Audit, cleanup and ship | 15 | Backlog | Pending |

Row count: 4 Linear issue rows, 4 with sync=Pending, 0 synced.

## Prior chain (7 Linear issue rows + 44 sub-issue rows = 51 rows)

| Linear issue | Title slice | v2.4 phase | Sub-issues | Status (verbatim) | Sync |
|---|---|---|---|---|---|
| SPE-40746 | Wave1 evidence n1 inventory (evidenced in .planning/graph-module/INVENTORY.md) | 8 | 7 | Backlog | Pending |
| SPE-40747 | Graph node stand-in; title resolves at paste time | 8 | 6 | Backlog | Pending |
| SPE-40748 | Graph node stand-in; title resolves at paste time | 14.4 | 7 | Backlog | Pending |
| SPE-40749 | Pools gsd-state unit of work (evidenced in .planning/graph-module/PLAN-pools.md) | 14.4 | 6 | Backlog | Pending |
| SPE-40750 | Graph node stand-in; title resolves at paste time | 14.7 | 6 | Backlog | Pending |
| SPE-40751 | Graph node stand-in; title resolves at paste time | 14.7 | 6 | Backlog | Pending |
| SPE-40752 | Graph node stand-in; title resolves at paste time | 15 | 6 | Backlog | Pending |

Row counts: 7 Linear issue rows + 44 Linear sub-issue rows = 51 rows, 51 with sync=Pending, 0 synced. Sub-issue distribution sums to 44 (7+6+7+6+6+6+6) with parent links staged at the issue row in the same table row.

## Notion mirror (56 rows: 1 Task + 11 Issues + 44 Sub-Issues)

| Level | Rows | Key | Status (verbatim) | Sync |
|---|---|---|---|---|
| Task (Autonogrammer GSD Roadmap Tracker root) | 1 | graph id, immutable after creation | Backlog | Pending |
| Issue mirror of new chain | 4 | same key as Linear counterpart | Backlog | Pending |
| Issue mirror of prior chain | 7 | ut-229f932c92 | Backlog | Pending |
| Sub-Issue mirror of prior sub-issues | 44 | ut-229f932c92, Parent Item points at the Issue of the same Graph ID | Backlog | Pending |

Row count: 56 Notion rows staged, 56 with sync=Pending, 0 synced.

Combined staged total: 55 Linear rows + 56 Notion rows = 111 rows, 111 with sync=Pending, 0 live writes.
