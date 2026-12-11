# UX Spec — T2484-ux Graph Engineering upgrade (LOFI, PROVISIONAL)

Task: T2484-ux · Correlation: 24844b3d-8121-45d5-8189-71e5302ff6c9 · Agent: A04 (UXD)

Brand guide: none supplied. System default theme used; `fidelity: lofi`, `provisional: true` (Figma unavailable — token repo + ASCII wireframe spec per degraded mode).
Tokens: `design/tokens.json` v1.0.0 (PROVISIONAL) — revalidated this run, no value changes. Validation evidence: `scripts/ux_tokens.py` PASS (23 tokens, 0 findings, all 6 measured pairs AA); bun twin PASS; `ux_token_name_check` conforming; `ux_spacing_scale_check` on_scale (base 4px); `ux_breakpoint_order_check` valid, starts at 0; `ux_focus_contrast_check` meets (lowest 5.62 ≥ 3); `ux_target_size_check` compliant; `ux_motion_duration_check` compliant; 8 `ux_contrast` pairs measured this run, lowest 6.18 ≥ 4.5.
`a11y.min_contrast` per screen = 6.18 (lowest ux_contrast ratio this run: color.focus-ring #1a56db on #ffffff), never a guess.
Component reuse: only existing design-system refs (ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button, ds/Alert, ds/Checklist, ds/ApprovalRecord) — no new component (L3), no brand change, no breaking token version. Python remains the default engine on every screen (US-14, AC-28).

---

## SCR-bindings-inventory

Flows: authenticated (maintainer, platform-engineer). Components: ds/RunTable, ds/StatusBadge, ds/Badge, ds/Button@primary.

| Section | Content | AC refs |
|---|---|---|
| Header | Inventory summary strip: 394 principal entries, owners complete, 18 native symbols, 376 gaps | AC-17, AC-18 |
| Body | Inventory table: capability, owner, coverage mark (native / gap) — 394 rows, 0 missing owners | AC-17, AC-18 |
| Body | Principal pack runs: 30 packs × golden input, parity verdict per run | AC-27 |
| Body | Shared entries: 25 entries × golden input, parity verdict per run | AC-29 |
| Engine | Engine indicator: Python default; result profile identical from either engine | AC-28 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Summary strip] 394 entries · 18 native · 376 gaps      |
+----------------------------------------------------------+
| capability     | owner       | coverage | verdict        |
| (394 rows)     |             | native   | pass           |
+----------------------------------------------------------+
| Pack runs      | 30 packs    | 0 divergences            |
| Shared runs    | 25 entries  | 0 divergences            |
+----------------------------------------------------------+
| Engine: python (default)  [Button: View evidence]        |
+----------------------------------------------------------+
```

States: default, loading (skeleton rows), error.network (retry), error.validation (inline), empty.no-results (no rows), success (parity banner).
Focus order: summary-strip → inventory-table → pack-runs → shared-runs → view-evidence-button.
AC refs: AC-17, AC-18, AC-27, AC-28, AC-29.

## SCR-engine-parity

Flows: authenticated (platform-engineer, security-auditor). Components: ds/RunTable, ds/Alert, ds/StatusBadge.

| Section | Content | AC refs |
|---|---|---|
| Header | Error-identity strip: 7 shared error codes, identical code string in either engine | AC-19 |
| Body | Retry-timing table: 20 samples per engine, median delay diff 0 ms, 0 divergences | AC-20 |
| Body | Secret-span list: 100 parity cases, 0 leaks, 100 span lists match exactly | AC-21 |
| Body | Claim contention: 2 owners → 1 grant, 0 partial grants, 1 refusal | AC-22 |
| Fallback | Stale-build banner: 1 warning per reason, 0 failures, Python answers the call | AC-30 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| [Alert] Stale native build: python fallback active       |
+----------------------------------------------------------+
| error code   | python | native | match                    |
| (7 codes)    |        |        | identical                |
+----------------------------------------------------------+
| retry        | 20 samples    | median diff 0 ms           |
| secret spans | 100 cases     | 0 leaks                    |
| claims       | 2 owners      | 1 grant, 1 refusal         |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: error-strip → parity-table → claim-view → fallback-alert-actions.
AC refs: AC-19, AC-20, AC-21, AC-22, AC-30.

## SCR-worker-pool

Flows: authenticated (operator). Components: ds/StatusBadge, ds/RunTable, ds/Button@ghost, ds/Alert.

| Section | Content | AC refs |
|---|---|---|
| Header | Pool meter: 30 pooled workers, cap enforced; 31st request refused E-CAPACITY | AC-23 |
| Body | Order list: diamond graph 10 nodes / 12 edges, front order shown, 0 violations | AC-24 |
| Alert | Refusal banner on the 31st spawn: E-CAPACITY, 0 extra spawns | AC-23 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| Pool: [######------] 30/30 workers   cap enforced        |
+----------------------------------------------------------+
| [Alert] 31st worker refused: E-CAPACITY                  |
+----------------------------------------------------------+
| order: start -> ... -> last     0 violations             |
| diamond 10 nodes / 12 edges                              |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: pool-meter → refusal-alert-actions → order-list.
AC refs: AC-23, AC-24.

## SCR-omp-dispatch

Flows: authenticated (integrator, orchestrator). Components: ds/Button@primary, ds/Badge, ds/Alert.

| Section | Content | AC refs |
|---|---|---|
| Form | Dispatch request: runtime select limited to claude / grok / omp; unknown runtime → E-INPUT, 0 spawns | AC-31 |
| Submit | Submit returns acceptance record; no completion observed at return | AC-25 |
| Wait | Wait returns 1 completion record for 1 task, exit code 0 | AC-26 |
| Envelope | Correlation id + task id round-trip unchanged through either engine | AC-32 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| runtime: [claude v][grok][omp]  (unknown -> E-INPUT)     |
| envelope: corr=... task=...   round-trip verified        |
+----------------------------------------------------------+
| [Button: Submit]  -> accepted                            |
| [Button: Wait]    -> completed (exit 0)                  |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: runtime-select → envelope-ids → submit-button → wait-button → dispatch-alert.
AC refs: AC-25, AC-26, AC-31, AC-32.

## SCR-release-evidence

Flows: authenticated (maintainer, release-manager). Components: ds/Checklist, ds/ApprovalRecord, ds/Button@primary, ds/Alert.

| Section | Content | AC refs |
|---|---|---|
| Header | Engine indicator: Python default remains (1 merge, 0 flips) | AC-28 |
| Body | Quality checklist: format + lint + strict type checks green, 0 findings, exit 0 | AC-33 |
| Body | Stub evidence: 18 stub entries match, 0 missing; 18 public names match stub file | AC-34, AC-35 |
| Body | Pure-Python import proof: SWARM_PURE_PYTHON=1 loads with 0 ImportError events | AC-36 |
| Body | Promotion evidence: 1 signed envelope record, 0 unsigned merges; rollback selector resolves Python in 1 step | AC-37, AC-38 |

ASCII wireframe (lofi):

```
+----------------------------------------------------------+
| Engine: python (default)    [Checklist]                  |
| format/lint/types ......... pass (0 findings)            |
| stubs 18/18 ................ pass                         |
| pure-python import ......... pass (0 ImportError)        |
| signed envelope ............ pass (1 record)             |
| rollback GSD_ENGINE=python .. pass (1 step, 0 loss)      |
+----------------------------------------------------------+
| [ApprovalRecord]  [Button: Promote]                      |
+----------------------------------------------------------+
```

States: default, loading, error.network, error.validation, empty.no-results, success.
Focus order: engine-indicator → checklist → approval-record → promote-button.
AC refs: AC-28, AC-33, AC-34, AC-35, AC-36, AC-37, AC-38.

## AC traceability (T2484-req AC-17..AC-38)

| AC | Screen(s) |
|---|---|
| AC-17, AC-18 | SCR-bindings-inventory |
| AC-19, AC-20, AC-21, AC-22 | SCR-engine-parity |
| AC-23, AC-24 | SCR-worker-pool |
| AC-25, AC-26 | SCR-omp-dispatch |
| AC-27, AC-28, AC-29 | SCR-bindings-inventory |
| AC-30 | SCR-engine-parity |
| AC-31, AC-32 | SCR-omp-dispatch |
| AC-33..AC-38 | SCR-release-evidence |

Prior AC-1..AC-16 remain covered by `docs/design/ux-spec.md` (T3742 screens); no AC is uncovered by this spec set.

## Dark-pattern lint

No fake urgency, no hidden costs, no default flip; engine choice and rollback stated in text (AC-28, AC-38). Secret spans are never rendered as raw values on any screen (AC-21, NFR-S2).
