# UX Spec — Tb26b-ux Enterprise Pattern Discipline, Tracker Mirrors and Graph Engineering (LOFI, PROVISIONAL)

Task: Tb26b-ux · Correlation: b26b7b90-2a1e-4ceb-a237-736b47683902 · Agent: A04 (UXD)
Capability: ux.spec. Sources: `docs/requirements/spec-Tb26b-req.md` (US-25 to US-30, AC-49 to AC-60, NFR-A2, NFR-I2), `docs/requirements/nfr.md` (NFR-A2 WCAG 2.2 AA 100%, NFR-I2 en-US 100%).

Brand guide: none supplied. System default theme used; `fidelity: lofi`, `provisional: true` (Figma unavailable — token repo + ASCII wireframe spec per degraded mode).
Tokens: `design/tokens.json` v1.0.0 (PROVISIONAL) — revalidated this run, no value changes. Validation evidence: `scripts/ux_tokens.py` PASS (23 tokens, 0 findings, all 6 measured pairs AA); bun twin PASS; `ux_token_name_check` conforming (23 names, depth 4, roots color/space/size/motion/breakpoint); `ux_spacing_scale_check` on_scale (base 4px); `ux_breakpoint_order_check` valid, starts at 0; `ux_focus_contrast_check` meets (lowest 5.62 ≥ 3); `ux_target_size_check` compliant; `ux_motion_duration_check` compliant; 8 `ux_contrast` pairs measured this run, lowest 6.18 ≥ 4.5.
`a11y.min_contrast` per screen = 6.18 (lowest ux_contrast ratio this run: color.focus-ring #1a56db on #ffffff), never a guess.
Component reuse: only existing design-system refs (ds/IssueTree, ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button, ds/Alert, ds/Checklist, ds/ApprovalRecord) — no new component (L3), no brand change, no breaking token version. Python remains the default engine on every screen. Graph views are table representations of nodes/links (accessible), never canvas-only.
Responsive: breakpoints base 0 / sm 640 / md 768 / lg 1024. Single column at base; summary strip above table at sm+; two-column evidence layout at lg. Interactive targets verified at base: btn-primary 44×44, btn-ghost 44×44, icon-button 24×24, row-action-link 24×24 (SC 2.5.8).
Motion: motion-fast 150ms, motion-standard 200ms (bound 300ms design-system convention); every animation has an instant reduced-motion variant.

---

## SCR-mirror-tracking

Flows: authenticated (maintainer). Components: ds/IssueTree, ds/Badge, ds/Button@ghost.

| Section | Content | AC refs |
|---|---|---|
| Header | Mirror summary: 12 outstanding phases → 12 Linear issues, 0 duplicate titles | AC-49 |
| Body | Issue list: 12 Linear issues, 1 Notion program page link per issue, 0 missing links | AC-50 |
| Body | Parent-link tree: 12 parent links, 0 orphaned sub-issues, 0 reversed links | AC-51, AC-52 |
| Body | Limit refusal recorded as tracker gap with text explanation (never hidden) | AC-49 (constraint) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary] 12 phases · 12 issues · 0 dup titles           |
+----------------------------------------------------------+
| issue      | notion page | parent                       |
| (12 rows)  | 1 link each | 1 parent, 0 orphans, 0 rev |
+----------------------------------------------------------+
| tracker gap note (if limit refused)    [Button: Evidence]|
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-results (no issues), success (mirror banner).
Focus order: mirror-summary → issue-list → notion-link-list → parent-link-tree → view-evidence-button.
AC refs: AC-49, AC-50, AC-51, AC-52.

## SCR-locked-manifests

Flows: authenticated (maintainer). Components: ds/Checklist, ds/ApprovalRecord, ds/Button@primary, ds/Alert.

| Section | Content | AC refs |
|---|---|---|
| Header | Build strip: locked mode fetch + build checks, exit code 0, 0 lock drift findings | AC-53 |
| Body | Manifest checklist: each locked manifest set verified, drift count inline | AC-53 |
| Body | Deny verdict record: 0 high-severity findings, 1 deny verdict recorded | AC-54 |
| Engine | Engine indicator: Python default remains | AC-53 (constraint) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| Engine: python (default)    [Checklist]                  |
| locked fetch+build ........ pass (0 drift, exit 0)       |
| deny verdict ............... recorded (1)                |
+----------------------------------------------------------+
| [ApprovalRecord]  [Button: View evidence]                |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-results (no manifests), success (zero-drift banner).
Focus order: build-strip → manifest-checklist → approval-record → view-evidence-button.
AC refs: AC-53, AC-54.

## SCR-pattern-gate

Flows: authenticated (maintainer). Components: ds/Checklist, ds/Alert, ds/StatusBadge, ds/ApprovalRecord.

| Section | Content | AC refs |
|---|---|---|
| Header | Gate strip: 0 high-severity violations remain, exit code 0 | AC-55 |
| Body | Violation list: per-path violations; promotion refused with 1 refusal record while count > 0 | AC-56 |
| Body | Promotion record: 0 promotions recorded while violations remain | AC-56 |
| Alert | High-severity finding banner: count + owner suggestion; never blocks reading the table | AC-55 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [StatusBadge] 0 high-severity violations · exit 0        |
+----------------------------------------------------------+
| path       | violations | promotion         |
| (rows)     | 0          | allowed (0 remain)|
+----------------------------------------------------------+
| [ApprovalRecord: refusal while violations remain]        |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-violations (count 0), success (promotion-allowed banner).
Focus order: gate-strip → violation-list → approval-record → view-evidence-button.
AC refs: AC-55, AC-56.

## SCR-scheduler-ready

Flows: authenticated (operator). Components: ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Ready summary: 4 ready tasks at run start, 0 stalled tasks present | AC-57 |
| Body | Slot table: 1 completed task → 1 slot reports idle, 0 tasks lost | AC-58 |
| Body | Capacity: 30 workers active → 29 remain after 1 completion, 0 spawns beyond 30 | AC-59 |
| Body | Ready order: 8 nodes / 7 predecessor links; 1 start node, 0 violations; recomputed after each completion | AC-60 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary] 4 ready · 0 stalled · cap 30                   |
+----------------------------------------------------------+
| slot       | state    | workers              |
| (rows)     | idle     | 29/30 remain, 0 beyond |
+----------------------------------------------------------+
| ready order: start -> ...     0 violations               |
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-ready (0 ready), success (ready banner).
Focus order: ready-summary → run-table → order-list → view-evidence-button.
AC refs: AC-57, AC-58, AC-59, AC-60.

## AC traceability (Tb26b-req AC-49..AC-60)

| AC | Screen(s) |
|---|---|
| AC-49, AC-50 | SCR-mirror-tracking |
| AC-51, AC-52 | SCR-mirror-tracking |
| AC-53, AC-54 | SCR-locked-manifests |
| AC-55, AC-56 | SCR-pattern-gate |
| AC-57, AC-58 | SCR-scheduler-ready |
| AC-59, AC-60 | SCR-scheduler-ready |

Prior AC-1..AC-48 remain covered by `docs/design/ux-spec.md` (T3742), `docs/design/ux-spec-t2484.md` (T2484) and `docs/design/ux-spec-t74c2.md` (T74c2); no AC is uncovered by this spec set.
NFR-A2 (WCAG 2.2 AA 100%, 0 violations) → `docs/design/a11y-requirements-tb26b.md`; NFR-I2 (en-US strings 100%) → all screens use en-US copy only, no locale switcher.

## Dark-pattern lint

No fake urgency, no hidden costs, no default flip; engine choice, tracker gaps, deny verdicts and promotion refusals stated in text (AC-53, AC-54, AC-56). Secrets are never rendered as raw values on any screen (NFR-S4). Validation failures are inline text, never blocking dialogs that hide the table.
