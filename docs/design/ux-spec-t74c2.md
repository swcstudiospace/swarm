# UX Spec — T74c2-ux Graph Engineering tranche (LOFI, PROVISIONAL)

Task: T74c2-ux · Correlation: 74c21365-b306-464b-bed8-4a60f55c495a · Agent: A04 (UXD)
Capability: ux.spec. Sources: `docs/requirements/spec-T74c2-req.md` (US-20 to US-24, AC-39 to AC-48, NFR-P3, NFR-S3), `docs/architecture/blueprint.md` §9 (UX surface is A04; NFR-A1 WCAG 2.2 AA 100%, NFR-I1 en-US 100%).

Brand guide: none supplied. System default theme used; `fidelity: lofi`, `provisional: true` (Figma unavailable — token repo + ASCII wireframe spec per degraded mode).
Tokens: `design/tokens.json` v1.0.0 (PROVISIONAL) — revalidated this run, no value changes. Validation evidence: `scripts/ux_tokens.py` PASS (23 tokens, 0 findings, all 6 measured pairs AA); bun twin PASS; `ux_token_name_check` conforming (23 names, depth 4, roots color/space/size/motion/breakpoint); `ux_spacing_scale_check` on_scale (base 4px); `ux_breakpoint_order_check` valid, starts at 0; `ux_focus_contrast_check` meets (lowest 5.62 ≥ 3); `ux_target_size_check` compliant; `ux_motion_duration_check` compliant; 8 `ux_contrast` pairs measured this run, lowest 6.18 ≥ 4.5.
`a11y.min_contrast` per screen = 6.18 (lowest ux_contrast ratio this run: color.focus-ring #1a56db on #ffffff), never a guess.
Component reuse: only existing design-system refs (ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button, ds/Alert, ds/Checklist, ds/ApprovalRecord) — no new component (L3), no brand change, no breaking token version. Python remains the default engine on every screen. Graph views are table representations of nodes/links (accessible), never canvas-only.

---

## SCR-graph-decomposition

Flows: authenticated (operator, maintainer). Components: ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Decomposition summary: 1 assignment → 10 subtasks, 12 predecessor links, 0 cycles, 0 dangling links | AC-39 |
| Body | Subtask table: subtask id, explicit predecessors (1 row per subtask, 10 rows), status badge | AC-39 |
| Body | Ready order list: 5 nodes / 4 links, 1 start node, 0 violations; p95 < 100ms (NFR-P3) noted | AC-40 |
| Body | Concurrent workers chip: up to 30 workers, only ready subtasks run | AC-39 (constraint) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary] 10 subtasks · 12 links · 0 cycles · 0 dangling  |
| subtask    | predecessors | status                       |
| (10 rows)  |              | queued/running/done          |
+----------------------------------------------------------+
| ready order: start -> ...           0 violations         |
| workers: 30 max · only ready run                             |
+----------------------------------------------------------+
| Engine: python (default)  [Button: View evidence]        |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (cycle/dangling inline), empty.no-results (0 subtasks), success (validation banner).
Focus order: graph-table → validation-summary → ready-order-list → view-evidence-button.
AC refs: AC-39, AC-40.

## SCR-capability-inventory

Flows: authenticated (platform-engineer, maintainer). Components: ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Binding summary: 394 principal entries, 18 bound to both engines, 376 gaps, 0 uncounted | AC-41 |
| Body | Inventory table: capability, owner, coverage mark (bound / gap) — counted rows, 0 uncounted | AC-41 |
| Body | Agent coverage: 30 agents × (individual + shared), 1 inventory row each, 0 missing agents | AC-42 |
| Engine | Engine indicator: Python default; bindings return identical outcomes from either engine | AC-41 (constraint) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary strip] 394 entries · 18 bound · 376 gaps · 0 unc |
+----------------------------------------------------------+
| capability     | owner       | coverage | agents         |
| (394 rows)     |             | bound    | 30 rows, 0 miss|
+----------------------------------------------------------+
| Engine: python (default)  [Button: View evidence]        |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-results (no rows), success (parity banner).
Focus order: inventory-summary → inventory-table → agent-coverage-table → view-evidence-button.
AC refs: AC-41, AC-42.

## SCR-parity-verification

Flows: authenticated (backend-engineer, platform-engineer). Components: ds/RunTable, ds/Alert, ds/StatusBadge.

| Section | Content | AC refs |
|---|---|---|
| Header | Parity strip: 376 Python-only entries run in either engine, 0 divergence cases across 376 runs | AC-43 |
| Body | Parity table: capability, python result, rust result, match (376 rows summarized) | AC-43 |
| Body | Retry timing: 10 samples per engine, median delay diff 0 ms, 0 divergences | AC-44 |
| Privacy | Secret-span note: 0 secret-span leaks across 376 entries (NFR-S3); spans never rendered raw | AC-43 (NFR-S3) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [StatusBadge] 376 runs · 0 divergences · median diff 0ms |
+----------------------------------------------------------+
| capability     | python | rust | match                    |
| (376 rows)     | pass   | pass | identical                |
+----------------------------------------------------------+
| secret spans: 0 leaks · never rendered raw                 |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: parity-summary → parity-table → timing-table → parity-alert-actions.
AC refs: AC-43, AC-44.

## SCR-orchestration-trace

Flows: authenticated (integrator, orchestrator). Components: ds/RunTable, ds/Badge, ds/Button@primary, ds/Alert.

| Section | Content | AC refs |
|---|---|---|
| Header | Request strip: 1 ultrathink orchestrate request, 1 correlation id | AC-45 |
| Body | Record list: 1 task record, 1 plan record, 1 result record; 3 records for 1 correlation, 0 missing | AC-45, AC-46 |
| Body | Envelope readout: correlation id + task id unchanged through handling | AC-45 |
| Submit | Evidence button opens record detail; no completion implied before result record exists | AC-45 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| request: ultrathink orchestrate · corr=...                 |
+----------------------------------------------------------+
| record     | kind   | status                 |
| 1 task     | task   | present                |
| 1 plan     | plan   | present                |
| 1 result   | result | present                |
+----------------------------------------------------------+
| [Button: View records]                                     |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: request-strip → record-list → envelope-ids → view-records-button.
AC refs: AC-45, AC-46.

## SCR-upgrade-quality

Flows: authenticated (maintainer, release-manager). Components: ds/Checklist, ds/ApprovalRecord, ds/Button@primary, ds/Alert.

| Section | Content | AC refs |
|---|---|---|
| Header | Upgrade strip: 1 upgrade, quality repeated after upgrade | AC-48 |
| Body | Format/lint checklist: 22 crates, 0 findings, exit code 0 | AC-47 |
| Body | Two-language checklist: both languages 0 findings each, exit code 0 | AC-48 |
| Engine | Engine indicator: Python default remains (0 flips) | AC-47 (constraint) |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| Engine: python (default)    [Checklist]                  |
| 22 crates format/lint ..... pass (0 findings, exit 0)    |
| language A ................ pass (0 findings, exit 0)    |
| language B ................ pass (0 findings, exit 0)    |
+----------------------------------------------------------+
| [ApprovalRecord]  [Button: View evidence]                |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: upgrade-strip → quality-checklist → approval-record → view-evidence-button.
AC refs: AC-47, AC-48.

## AC traceability (T74c2-req AC-39..AC-48)

| AC | Screen(s) |
|---|---|
| AC-39, AC-40 | SCR-graph-decomposition |
| AC-41, AC-42 | SCR-capability-inventory |
| AC-43, AC-44 | SCR-parity-verification |
| AC-45, AC-46 | SCR-orchestration-trace |
| AC-47, AC-48 | SCR-upgrade-quality |

Prior AC-1..AC-38 remain covered by `docs/design/ux-spec.md` (T3742) and `docs/design/ux-spec-t2484.md` (T2484); no AC is uncovered by this spec set.
NFR-P3 (p95 < 100ms ready-order, 30 agents) → SCR-graph-decomposition header; NFR-S3 (0 secret-span leaks across 376 entries) → SCR-parity-verification privacy row.

## Dark-pattern lint

No fake urgency, no hidden costs, no default flip; engine choice and rollback stated in text. Secret spans are never rendered as raw values on any screen (NFR-S3). Validation failures are inline text, never blocking dialogs that hide the table.
