# A11y Requirements — Te0e1-ux (WCAG 2.2 AA)

Task: Te0e1-ux · Correlation: e0e1a725-fba3-45ba-97a9-001f5b6fa840 · Agent: A04 (UXD)
Target: WCAG 2.2 AA for 100% of templates (NFR-A4). All values measured this run; nothing carried from earlier runs.

| Area | WCAG 2.2 criterion | Threshold | Measured value (tool, this run) | Status |
|---|---|---|---|---|
| Text contrast | SC 1.4.3 | 4.5 normal text | color.text #111111 on #ffffff → 18.88 (`ux_contrast`) | PASS |
| Muted text contrast | SC 1.4.3 | 4.5 normal text | #595959 on #ffffff → 7.0 (`ux_contrast`) | PASS |
| Success text | SC 1.4.3 | 4.5 normal text | #166534 on #ffffff → 7.13 (`ux_contrast`) | PASS |
| Error text | SC 1.4.3 | 4.5 normal text | #b91c1c on #ffffff → 6.47 (`ux_contrast`) | PASS |
| Warning text | SC 1.4.3 | 4.5 normal text | #92400e on #ffffff → 7.09 (`ux_contrast`) | PASS |
| Focus-indicator colour on white | SC 1.4.11 | 3.0 non-text | #1a56db on #ffffff → 6.18 (`ux_contrast` and `ux_focus_contrast_check`) | PASS |
| Inverse button label | SC 1.4.3 | 4.5 normal text | #ffffff on #1a56db → 6.18 (`ux_contrast`) | PASS |
| Focus-indicator colour on surface | SC 1.4.11 | 3.0 non-text | #1a56db on #f3f4f6 → 5.62 (`ux_focus_contrast_check`, lowest 5.62, meets) | PASS |
| Text on surface | SC 1.4.3 | 4.5 normal text | #111111 on #f3f4f6 → 17.15 (`ux_contrast`) | PASS |
| Muted text on surface | SC 1.4.3 | 4.5 normal text | #595959 on #f3f4f6 → 6.36 (`ux_contrast`) | PASS |
| Tone ramps | SC 1.4.3 (context) | monotonic luminance | No tone ramp defined in `design/tokens.json` (23 tokens, no 50→900 scale) → `ux_scale_monotonic_check` not applicable | NOT AUDITED (no ramp to check) |
| Token structure | N/A (design-system shape) | W3C design-tokens shape, AA pairs | `scripts/ux_tokens.py` PASS 0 findings; bun twin PASS; `ux_token_name_check` conforming (23 names, depth 4, roots color/space/size/motion/breakpoint); `ux_spacing_scale_check` on_scale base 4; `ux_breakpoint_order_check` valid starts_at_zero | PASS |
| Token gate | N/A | 4.5 for normal-text pairs | Script `contrast` pairs all AA (18.88, 7.0, 7.13, 6.47, 7.09, 6.18) | PASS |
| Token release | N/A (semver) | breaking needs L3 | No token values changed this run (file read, values identical to v1.0.0 PROVISIONAL); no bump, l3_required false. `ux_token_semver_impact` skipped:tool-missing (not returned by `swarm_catalog` for A04 this run) | PASS (with skipped tool noted) |
| Target size | SC 2.5.8 | 24 CSS px minimum | 4 targets (btn-primary 44, btn-ghost 44, icon-button 24, row-action-link 24) → `ux_target_size_check` compliant true, 0 failing | PASS |
| Motion | SC 2.2.2 (bound) + reduced-motion policy | ≤ 300 ms bound, reduced-motion variant | motion-fast 150 ms, motion-standard 200 ms → `ux_motion_duration_check` compliant true, max 200 ms | PASS |
| Focus order & visibility | SC 2.4.3, SC 2.4.7 | logical order, visible ring, no traps | Focus order per screen in `docs/design/ux-spec-te0e1.md`; visible ring via color.focus-ring (5.62 lowest, ≥ 3); `ux_spec_completeness_check` skipped:tool-missing this run, focus orders hand-verified present on all 5 screens | PASS (spec; A06 implements) |
| State coverage | UX system rule (100% state coverage) | default/loading/error/empty/success per screen | All 5 screens declare default, loading, error.network, error.validation, empty.*, success; `ux_state_coverage_check` complete (5/5) | PASS |
| AC traceability | UX system rule | 100% AC coverage, no orphan screens | Hand trace against `docs/acceptance.md` AC-73..AC-84: coverage 100% (12/12), 0 uncovered, 0 orphan screens. `ux_ac_trace_check` skipped:tool-missing this run | PASS (hand trace) |

Lowest measured normal-text ratio this run: 6.18 (`a11y.min_contrast = 6.18` on every screen in the spec).
Areas not audited: tone-ramp luminance monotonicity (no ramp exists in the token file). No other area is unaudited.
Gate: `shared_verdict` ["info"] → pass.
