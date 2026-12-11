# UX Spec — T3742 Quality Programme (LOFI, PROVISIONAL)

Brand guide: none supplied. System default theme used; `fidelity: lofi`, `provisional: true`.
Tokens: `design/tokens.json` v1.0.0 (PROVISIONAL).

## SCR-quality-gate

Flows: authenticated (reviewer). Components: ds/StatusBadge, ds/RunTable, ds/Button@primary, ds/Alert.

| Section | Content |
|---|---|
| Header | Phase verdict strip: parity (AC-5), workspace suite (AC-7, AC-8), sweep findings (AC-11, AC-12), CI gate (AC-15) |
| Body | Per-phase run table: gate, verdict, evidence link, timestamp |
| Failure | Red alert with finding count and owner suggestion; never blocks reading the table |

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-results (no runs yet), success (all-green banner).
Focus order: verdict-strip → run-table → alert-actions → primary-cta.
AC refs: AC-5, AC-6, AC-7, AC-8, AC-11, AC-12, AC-15, AC-16.

## SCR-linear-tracking

Flows: authenticated (maintainer). Components: ds/IssueTree, ds/Badge, ds/Button@ghost.

| Section | Content |
|---|---|
| Header | 8 outstanding phases count (AC-3) |
| Body | Phase → issue → sub-issue tree, parent link per issue (AC-4) |
| Duplicate | Warning state when duplicate titles detected (0 allowed) |

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: phase-list → issue-tree → parent-link → actions.
AC refs: AC-3, AC-4.

## SCR-release

Flows: authenticated (maintainer). Components: ds/Checklist, ds/ApprovalRecord, ds/Button@primary, ds/Alert.

| Section | Content |
|---|---|
| Header | Engine indicator: Python default (AC-6, AC-16) |
| Body | Phase 15 evidence checklist: ship assess (AC-13), cleanup approval (AC-14), real-host matrix (AC-9), audit 14.7-01 (AC-10) |
| Gate | Merge button disabled until all-green CI (AC-15); explanation text, no dark pattern |

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: engine-indicator → checklist → approval-record → merge-button.
AC refs: AC-6, AC-9, AC-10, AC-13, AC-14, AC-15, AC-16.

## AC traceability

AC-1, AC-2 (US-1) → recovery inventory screen (part of SCR-linear-tracking tree root).
AC-3, AC-4 → SCR-linear-tracking. AC-5..AC-8, AC-11, AC-12, AC-15 → SCR-quality-gate.
AC-9, AC-10, AC-13, AC-14 → SCR-release. AC-15, AC-16 → both quality-gate and release.
NFR-A1 (WCAG 2.2 AA) → a11y-requirements.md.

## Dark-pattern lint

No fake urgency, no hidden costs, merge gating explained in text (AC-15).
