# UX Spec — T6dc4-ux Self-Improving Swarm with Tool Creator (LOFI, PROVISIONAL)

Task: T6dc4-ux · Correlation: 6dc4dd92-ad0a-45e3-9512-30ecd1d7a287 · Agent: A04 (UXD)
Capability: ux.spec. Sources: `docs/requirements/spec-T6dc4-req.md` (US-31 to US-36, AC-61 to AC-72, NFR-A3, NFR-I3), `docs/requirements/nfr.md` (NFR-A3 WCAG 2.2 AA 100%, NFR-I3 en-US 100%). Architecture blueprint is the Tb26b baseline (`docs/architecture/blueprint.md` v2.7); A03's T6dc4 redesign runs in parallel, so no new container or operation is assumed here.

Brand guide: none supplied. System default theme used; `fidelity: lofi`, `provisional: true` (Figma unavailable — token repo + ASCII wireframe spec per degraded mode).
Tokens: `design/tokens.json` v1.0.0 (PROVISIONAL) — revalidated this run, no value changes. Validation evidence: `scripts/ux_tokens.py` PASS (23 tokens, 0 findings, all 6 measured pairs AA); bun twin PASS; `ux_token_name_check` conforming (23 names, depth 4, roots color/space/size/motion/breakpoint); `ux_spacing_scale_check` on_scale (base 4px); `ux_breakpoint_order_check` valid, starts at 0; `ux_focus_contrast_check` meets (lowest 5.62 ≥ 3); `ux_target_size_check` compliant; `ux_motion_duration_check` compliant; 8 `ux_contrast` pairs measured this run, lowest 6.18 ≥ 4.5.
`a11y.min_contrast` per screen = 6.18 (lowest ux_contrast ratio this run: color.focus-ring #1a56db on #ffffff), never a guess.
Component reuse: only existing design-system refs (ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button, ds/Alert, ds/Checklist, ds/ApprovalRecord) — no new component (L3), no brand change, no breaking token version. Python remains the default engine on every screen. The creator registers Python and shared capability rows only; native exports hold at 18. Active workers hold at 30 with 0 spawns beyond the cap. Secrets are never rendered as raw values on any screen.
Responsive: breakpoints base 0 / sm 640 / md 768 / lg 1024. Single column at base; summary strip above table at sm+; two-column evidence layout at lg. Interactive targets verified at base: btn-primary 44×44, btn-ghost 44×44, icon-button 24×24, row-action-link 24×24 (SC 2.5.8).
Motion: motion-fast 150ms, motion-standard 200ms (bound 300ms design-system convention); every animation has an instant reduced-motion variant.

---

## SCR-creator-request

Flows: authenticated (operator, maintainer). Components: ds/StatusBadge, ds/Badge, ds/Alert, ds/Button@ghost.

| Section | Content | AC refs |
|---|---|---|
| Header | Request strip: 1 missing-capability request from 1 of 30 agents; verdict record count 1, 0 lost requests | AC-61 |
| Body | Reachability table: 30 creator entries, 1 per agent, 0 missing agents | AC-62 |
| Engine | Engine indicator: Python default remains; creator is a Python/shared capability, not a new native export | AC-61 (constraint) |
| Alert | Lost-request warning banner: count of unrecorded requests; never hides the table | AC-61 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [StatusBadge] 1 request · 1 verdict · 0 lost             |
+----------------------------------------------------------+
| agent   | creator entry | verdict        |
| (30 rows) | 1 each      | 1 recorded     |
+----------------------------------------------------------+
| Engine: python (default)    [Button: View evidence]      |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-requests (0 requests), success (verdict banner).
Focus order: request-strip → reachability-table → evidence-button.
AC refs: AC-61, AC-62.

## SCR-gap-listing

Flows: authenticated (maintainer). Components: ds/RunTable, ds/Badge, ds/Alert, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Gap summary: 10 session records with 0 matching tools → 10 gap records, 0 uncounted gaps | AC-63 |
| Body | Gap table: 1 gap record per session, 1 session link per gap, 0 dangling links | AC-64 |
| Body | Session link column: each gap row links back to its session record for audit | AC-64 |
| Alert | Uncounted-gap banner: count of sessions not yet listed; never auto-dismisses | AC-63 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary] 10 sessions · 0 matching tools · 10 gaps       |
+----------------------------------------------------------+
| session  | gap record | session link  |
| (10 rows)  | 1 each     | 1 back, 0 dangling |
+----------------------------------------------------------+
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-gaps (0 sessions), success (all-counted banner).
Focus order: gap-summary → gap-table → view-evidence-button.
AC refs: AC-63, AC-64.

## SCR-capability-register

Flows: authenticated (platform-engineer, maintainer). Components: ds/Checklist, ds/RunTable, ds/ApprovalRecord, ds/StatusBadge.

| Section | Content | AC refs |
|---|---|---|
| Header | Register strip: 1 new capability with 1 owner and 1 test record, 0 missing owners | AC-65 |
| Body | Register table: 1 register row per new capability, 0 duplicate rows | AC-66 |
| Body | Revision panel: 1 session pattern → 0 regressions, 1 improvement record | AC-67 |
| Body | Parity strip: 0 divergence cases across 1 run; Python default remains | AC-68 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Checklist] new capability · 1 owner · 1 test · 0 miss   |
+----------------------------------------------------------+
| capability | owner | register row | improvement |
| (rows)     | 1     | 1, 0 dup     | 0 regress, 1 rec |
+----------------------------------------------------------+
| parity: 0 divergences / 1 run · Engine: python (default) |
| [ApprovalRecord] [Button: View evidence]                 |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-capabilities (0 rows), success (registered banner).
Focus order: register-strip → register-table → revision-panel → parity-strip → view-evidence-button.
AC refs: AC-65, AC-66, AC-67, AC-68.

## SCR-specialist-gate

Flows: authenticated (orchestrator, release-manager). Components: ds/Checklist, ds/ApprovalRecord, ds/Alert, ds/Badge, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Specialist summary: 1 domain with 0 specialists → 1 new agent, 1 owner record, 1 capability set | AC-69 |
| Body | Capacity strip: 30 active workers → 30 remain after 1 new agent starts, 0 spawns beyond 30 | AC-70 |
| Body | Gate checklist: 1 creator run with 1 high-severity finding → promotion refused, 1 refusal record, 0 promotions | AC-71 |
| Body | Pattern verdict: 0 high-severity violations remain on the merge path when promotion is allowed | AC-72 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary] 1 new agent · 1 owner · 1 capability set       |
| workers: 30 active · 30 remain · 0 spawns beyond 30      |
+----------------------------------------------------------+
| [Checklist] high-severity findings: 1 → promotion REFUSED|
| refusal record: 1 · promotions while blocked: 0          |
+----------------------------------------------------------+
| violations on merge path: 0 → [ApprovalRecord]           |
| [Button: View evidence]                                   |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-domains (0 domains), success (specialist-ready banner).
Focus order: specialist-summary → capacity-strip → gate-checklist → approval-record → view-evidence-button.
AC refs: AC-69, AC-70, AC-71, AC-72.

## AC traceability (T6dc4-req AC-61..AC-72)

| AC | Screen(s) |
|---|---|
| AC-61, AC-62 | SCR-creator-request |
| AC-63, AC-64 | SCR-gap-listing |
| AC-65, AC-66, AC-67, AC-68 | SCR-capability-register |
| AC-69, AC-70, AC-71, AC-72 | SCR-specialist-gate |

Prior AC-1..AC-60 remain covered by `docs/design/ux-spec.md` (T3742), `docs/design/ux-spec-t2484.md` (T2484), `docs/design/ux-spec-t74c2.md` (T74c2) and `docs/design/ux-spec-tb26b.md` (Tb26b); no AC is uncovered by this spec set.
NFR-A3 (WCAG 2.2 AA 100%, 0 violations) → `docs/design/a11y-requirements-t6dc4.md`; NFR-I3 (en-US strings 100%) → all screens use en-US copy only, no locale switcher.

## Dark-pattern lint

No fake urgency, no hidden costs, no default flip; verdict records, gap counts, refusal records and cap status stated in text (AC-61, AC-63, AC-70, AC-71). Promotion refusal is shown as an explicit record, never as a silently disabled button without explanation. Secrets are never rendered as raw values on any screen (NFR-S5). Validation failures are inline text, never blocking dialogs that hide the table.
