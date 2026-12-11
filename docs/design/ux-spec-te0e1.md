# UX Spec — Te0e1-ux Enterprise Patterns, GSD Traceability, Graph Engineering and Self-Improving Swarm (LOFI, PROVISIONAL)

Task: Te0e1-ux · Correlation: e0e1a725-fba3-45ba-97a9-001f5b6fa840 · Agent: A04 (UXD)
Capability: ux.spec. Sources: `docs/requirements/spec-Te0e1-req.md` (US-37..US-42, AC-73..AC-84, NFR-A4, NFR-I4), `docs/requirements/brief-Te0e1-req.md`, `docs/acceptance.md` (T5059-req AC-73..AC-84). Architecture blueprint is A03's parallel Te0e1-arch design; no new container or operation is assumed here. Earlier tranches remain covered by `docs/design/ux-spec.md`, `ux-spec-t2484.md`, `ux-spec-t74c2.md`, `ux-spec-tb26b.md`, `ux-spec-t6dc4.md`, `ux-spec-t5059.md`, `ux-spec-te303.md` (byte-identical brief, stable IDs, no renumbering per Te0e1-req).

Brand guide: none supplied. System default theme used; `fidelity: lofi`, `provisional: true` (Figma unavailable — token repo + ASCII wireframe spec per degraded mode).
Tokens: `design/tokens.json` v1.0.0 (PROVISIONAL) — no value changes. Validation evidence (this run): `scripts/ux_tokens.py` PASS (23 tokens, 8 colours, 0 findings, all 6 measured pairs AA) and bun twin PASS (1 file, 0 findings); `ux_token_name_check` conforming (23 names, depth 4, roots color/space/size/motion/breakpoint); `ux_spacing_scale_check` on_scale (base 4px, multiples 1,2,3,4,6,10); `ux_breakpoint_order_check` valid, starts_at_zero (base 0 / sm 640 / md 768 / lg 1024); `ux_focus_contrast_check` meets (ratios 6.18, 5.62, lowest 5.62 ≥ 3); `ux_target_size_check` compliant (4/4, 0 failing); `ux_motion_duration_check` compliant (max 200ms ≤ 300ms bound, both with reduced-motion variants); `ux_state_coverage_check` complete (5/5 required families). `ux_contrast` this run: #111111/#ffffff 18.88, #595959/#ffffff 7.0, #166534/#ffffff 7.13, #b91c1c/#ffffff 6.47, #92400e/#ffffff 7.09, #ffffff/#1a56db 6.18, #111111/#f3f4f6 17.15, #595959/#f3f4f6 6.36 — all ≥ 4.5. `shared_verdict` ["info"] → pass. `ux_token_semver_impact` / `ux_spec_completeness_check` / `ux_ac_trace_check` not returned by `swarm_catalog` for A04 this run → recorded skipped:tool-missing; AC trace was verified by hand against `docs/acceptance.md` (12/12 traced, no orphans) and state coverage via `ux_state_coverage_check`. No token values changed, so no semver bump and no L3 approval needed (tokens stay 1.0.0).
`a11y.min_contrast` per screen = 6.18 (lowest `ux_contrast` ratio this run: #ffffff on #1a56db and #1a56db on #ffffff), never a guess.
Component reuse: only existing design-system refs (ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button, ds/Alert, ds/Checklist, ds/ApprovalRecord, ds/IssueTree) — no new component (L3), no brand change, no breaking token version. Python remains the default engine on every screen; active workers hold at 30 with 0 spawns beyond the cap. Graph views are table representations of nodes/links (accessible), never canvas-only. Secrets are never rendered as raw values on any screen.
Responsive: breakpoints base 0 / sm 640 / md 768 / lg 1024. Single column at base; summary strip above table at sm+; two-column evidence layout at lg. Interactive targets verified: btn-primary 44×44, btn-ghost 44×44, icon-button 24×24, row-action-link 24×24 (SC 2.5.8).
Motion: motion-fast 150ms, motion-standard 200ms (bound 300ms design-system convention); every animation has an instant reduced-motion variant.

---

## SCR-pattern-catalog

Flows: authenticated (maintainer, developer). Components: ds/StatusBadge, ds/RunTable, ds/Badge, ds/Alert, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Catalog strip: 1 codebase in scope → 1 catalog entry, 1 owner, 1 review record | AC-73 |
| Body | Catalog table: 1 row per pattern entry, owner column and review-record column | AC-73 |
| Body | Conformance strip: 0 high-severity violations across 1 scan | AC-74 |
| Alert | Violation banner: count when violations > 0; never hides the table | AC-74 |
| Engine | Engine indicator: Python default remains | AC-73 (constraint) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [StatusBadge] 1 codebase · 1 entry · 1 owner · 1 review  |
+----------------------------------------------------------+
| pattern | owner | review record | violations            |
| (rows)  | 1     | 1             | 0 high-severity       |
+----------------------------------------------------------+
| violations: 0 / 1 scan · Engine: python (default)        |
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-patterns (0 entries), success (conformance banner).
Focus order: catalog-strip → catalog-table → view-evidence-button.
AC refs: AC-73, AC-74.

Machine-readable spec (output_format shape):

```json
{ "screen_id": "SCR-pattern-catalog", "flows": ["authenticated"], "states": ["default", "loading", "error.network", "error.validation", "empty.no-patterns", "success"], "components": [{"ref": "ds/StatusBadge", "props": {}}, {"ref": "ds/Badge", "props": {"variant": "status"}}], "a11y": {"target": "WCAG-2.2-AA", "focus_order": ["catalog-strip", "catalog-table", "view-evidence-button"], "min_contrast": 6.18}, "tokens_version": "1.0.0", "fidelity": "lofi", "provisional": true, "acceptance_refs": ["AC-73", "AC-74"] }
```

## SCR-gsd-tracking

Flows: authenticated (delivery lead, maintainer). Components: ds/IssueTree, ds/Badge, ds/StatusBadge, ds/Alert, ds/Button@ghost.

| Section | Content | AC refs |
|---|---|---|
| Header | Phase count: 12 outstanding GSD phases → 12 Linear issues, 0 duplicate titles | AC-75 |
| Body | Phase → issue → sub-issue tree (IssueTree), 1 Notion program page link per issue | AC-75 |
| Body | Parent-link column: 1 parent link per sub-issue, 0 orphaned, 0 reversed | AC-76 |
| Warning | Duplicate-title warning when duplicates are detected (0 allowed) | AC-75 |
| Alert | Orphaned-sub-issue banner: count of sub-issues with no parent | AC-76 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Badge] 12 phases · 12 issues · 0 duplicate titles       |
+----------------------------------------------------------+
| phase → issue → sub-issue (IssueTree)                    |
| 12 sub-issues · 12 parent links · 0 orphaned             |
| Notion page: 1 link per issue                            |
+----------------------------------------------------------+
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton tree), error.network (retry), error.validation (inline), empty.no-phases (0 phases), success (mirrored banner).
Focus order: phase-list → issue-tree → parent-link → view-evidence-button.
AC refs: AC-75, AC-76.

```json
{ "screen_id": "SCR-gsd-tracking", "flows": ["authenticated"], "states": ["default", "loading", "error.network", "error.validation", "empty.no-phases", "success"], "components": [{"ref": "ds/IssueTree", "props": {}}, {"ref": "ds/Badge", "props": {"variant": "status"}}], "a11y": {"target": "WCAG-2.2-AA", "focus_order": ["phase-list", "issue-tree", "parent-link", "view-evidence-button"], "min_contrast": 6.18}, "tokens_version": "1.0.0", "fidelity": "lofi", "provisional": true, "acceptance_refs": ["AC-75", "AC-76"] }
```

## SCR-task-graph

Flows: authenticated (swarm operator). Components: ds/RunTable, ds/StatusBadge, ds/Badge, ds/Alert, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Graph summary: 1 graph, 10 nodes, 12 predecessor links, 1 start node, 0 violations | AC-77 |
| Body | Ready-order table: node, owner, predecessor count, ready position (table, never canvas-only) | AC-77 |
| Body | Stalled panel: stalled nodes with owner per node; 0 stalled tasks unreported | AC-78 |
| Capacity | Worker strip: 30 active workers, 30 remain, 0 spawns beyond cap | AC-78 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary] 10 nodes · 12 links · 1 start · 0 violations   |
+----------------------------------------------------------+
| node | owner | ready order | status                      |
| (10) | per node | computed | queued/running/done/stalled |
+----------------------------------------------------------+
| stalled: listed with owner · workers: 30 active          |
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-nodes (0 nodes), success (ready banner).
Focus order: graph-summary → node-table → stalled-filter → view-evidence-button.
AC refs: AC-77, AC-78.

```json
{ "screen_id": "SCR-task-graph", "flows": ["authenticated"], "states": ["default", "loading", "error.network", "error.validation", "empty.no-nodes", "success"], "components": [{"ref": "ds/RunTable", "props": {}}, {"ref": "ds/StatusBadge", "props": {}}], "a11y": {"target": "WCAG-2.2-AA", "focus_order": ["graph-summary", "node-table", "stalled-filter", "view-evidence-button"], "min_contrast": 6.18}, "tokens_version": "1.0.0", "fidelity": "lofi", "provisional": true, "acceptance_refs": ["AC-77", "AC-78"] }
```

## SCR-tool-shelf

Flows: authenticated (agent, maintainer, platform-engineer). Components: ds/RunTable, ds/StatusBadge, ds/Badge, ds/Alert, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Shelf search: 30 agents, 1 shared shelf; search for 1 capability returns 1 catalog row | AC-79 |
| Body | Shelf table: 1 row per capability, 0 duplicate rows | AC-79 |
| Body | Reuse panel: 1 approved tool per capability → 1 reuse record, 0 duplicate requests | AC-80 |
| Body | Proposal panel: 10 session records with 0 matching tools → 10 proposals, 0 uncounted gaps | AC-81 |
| Body | Session-link column: 1 proposal → 1 session, 0 dangling links | AC-82 |
| Alert | Uncounted-gap banner: count of sessions not yet captured; never auto-dismisses | AC-81 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Search] 30 agents · 1 shelf · 1 capability → 1 row      |
+----------------------------------------------------------+
| capability | row | reuse record | duplicate requests     |
| (rows)     | 1, 0 dup | 1, 0 dup |                       |
+----------------------------------------------------------+
| proposals: 10 sessions · 10 proposals · 0 uncounted      |
| session link: 1 per proposal · 0 dangling                |
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-tools (0 rows), empty.no-proposals (0 sessions), success (shelf-ready banner).
Focus order: shelf-search → shelf-table → proposal-table → view-evidence-button.
AC refs: AC-79, AC-80, AC-81, AC-82.

```json
{ "screen_id": "SCR-tool-shelf", "flows": ["authenticated"], "states": ["default", "loading", "error.network", "error.validation", "empty.no-tools", "empty.no-proposals", "success"], "components": [{"ref": "ds/RunTable", "props": {}}, {"ref": "ds/Badge", "props": {"variant": "status"}}], "a11y": {"target": "WCAG-2.2-AA", "focus_order": ["shelf-search", "shelf-table", "proposal-table", "view-evidence-button"], "min_contrast": 6.18}, "tokens_version": "1.0.0", "fidelity": "lofi", "provisional": true, "acceptance_refs": ["AC-79", "AC-80", "AC-81", "AC-82"] }
```

## SCR-governance-gate

Flows: authenticated (swarm governor, release manager). Components: ds/Checklist, ds/ApprovalRecord, ds/StatusBadge, ds/Alert, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Gate checklist: 1 proposed tool with 1 high-severity finding → promotion REFUSED, 1 refusal record, 0 promotions | AC-83 |
| Body | Approval panel: 1 proposed tool with 0 high-severity findings → 1 approval record, 1 test record | AC-84 |
| Body | Pattern verdict: 0 high-severity violations remain when approval is allowed | AC-84 (constraint) |
| Alert | Refusal record banner: stated in text, never a silently disabled button | AC-83 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Checklist] high-severity: 1 → promotion REFUSED         |
| refusal record: 1 · promotions while blocked: 0          |
+----------------------------------------------------------+
| approval: 1 record · 1 test record · violations: 0       |
| [ApprovalRecord] [Button: View evidence]                 |
+----------------------------------------------------------+
```

States: default, loading (skeleton checklist), error.network (retry), error.validation (inline), empty.no-proposals (0 proposals), success (gate banner).
Focus order: gate-checklist → approval-record → view-evidence-button.
AC refs: AC-83, AC-84.

```json
{ "screen_id": "SCR-governance-gate", "flows": ["authenticated"], "states": ["default", "loading", "error.network", "error.validation", "empty.no-proposals", "success"], "components": [{"ref": "ds/Checklist", "props": {}}, {"ref": "ds/ApprovalRecord", "props": {}}], "a11y": {"target": "WCAG-2.2-AA", "focus_order": ["gate-checklist", "approval-record", "view-evidence-button"], "min_contrast": 6.18}, "tokens_version": "1.0.0", "fidelity": "lofi", "provisional": true, "acceptance_refs": ["AC-83", "AC-84"] }
```

## AC traceability (Te0e1-req AC-73..AC-84)

| AC | Screen(s) |
|---|---|
| AC-73, AC-74 | SCR-pattern-catalog |
| AC-75, AC-76 | SCR-gsd-tracking |
| AC-77, AC-78 | SCR-task-graph |
| AC-79, AC-80, AC-81, AC-82 | SCR-tool-shelf |
| AC-83, AC-84 | SCR-governance-gate |

Prior AC-1..AC-72 remain covered by `docs/design/ux-spec.md` (T3742), `docs/design/ux-spec-t2484.md` (T2484), `docs/design/ux-spec-t74c2.md` (T74c2), `docs/design/ux-spec-tb26b.md` (Tb26b), `docs/design/ux-spec-t6dc4.md` (T6dc4), `docs/design/ux-spec-t5059.md` (T5059) and `docs/design/ux-spec-te303.md` (Te303, same tranche); no AC is uncovered by this spec set. Hand trace: coverage 100%, 12/12 traced, 0 orphan screens (`ux_ac_trace_check` skipped:tool-missing this run).
NFR-A4 (WCAG 2.2 AA 100%, 0 violations) → `docs/design/a11y-requirements-te0e1.md`; NFR-I4 (en-US strings 100%) → all screens use en-US copy only, no locale switcher.

## Dark-pattern lint

No fake urgency, no hidden costs, no default flip; catalog entries, review records, duplicate counts, orphan counts, stalled counts, duplicate-request counts, uncounted-gap counts, refusal records and cap status stated in text (AC-73, AC-75, AC-77, AC-79, AC-81, AC-83, AC-78). Promotion refusal is shown as an explicit record, never as a silently disabled button without explanation. Validation failures are inline text, never blocking dialogs that hide the table. Secrets are never rendered as raw values on any screen (NFR-S6).
