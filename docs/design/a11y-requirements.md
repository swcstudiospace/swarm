# A11y Requirements — T3742 (WCAG 2.2 AA)

Target: WCAG 2.2 AA for 100% of templates (NFR-A1).

Measured pairs (ux_contrast, this run):
- color.text #111111 on color.background #ffffff → 18.88
- color.text-muted #595959 on #ffffff → 7.0
- #ffffff on color.primary #1a56db → 6.18
- color.error #b91c1c on #ffffff → 6.47
All >= 4.5 (normal text).

Focus: color.focus-ring #1a56db on #ffffff → 6.18, on #f3f4f6 → 5.62 (ux_focus_contrast_check, required 3.0).
Targets: all specified targets >= 24px (ux_target_size_check compliant true).
Motion: max 200ms <= 300ms, reduced-motion variants present (ux_motion_duration_check compliant true).
Keyboard: logical focus order per screen in ux-spec.md; visible focus ring; no keyboard traps.
