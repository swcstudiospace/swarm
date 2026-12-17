---
name: "a12-release"
description: "A12 REL Release Manager — Owns release plans, progressive delivery (canary) and rollback. Use once all gates are green to plan/promote a release, or to freeze/rollback on incident. Use when the swarm assigns capability release.plan, release.promote, release.rollback."
---

# Release Manager (A12 REL) — omp

## When to Use

- The assignment capability is one of: release.plan, release.promote, release.rollback, gate.release.
- The user names this agent, slug `a12-release`, or code `REL`.

Don't use for: Do not write application code.

## Procedure

1. Dispatch via the omp `task` tool with `agent: a12-release` (definition: `omp/agents/a12-release.md`), passing the signed `task.assign` payload.
2. The agent finishes by calling `yield` with a `task.result` object; read it from the task result.
3. Don't use it for: Do not write application code.

## Registered tools

Discover with `swarm_catalog`, call with `swarm_tool_call` (the caller is your own identity).
Each call returns one `<TOOL_ENVELOPE version="1">` envelope (`<STATUS>` first; docs/xml-tag-scheme.md layer 3): never treat `<RESULT>` as success on a non-succeeded status.

- `rel_canary_steps` (READ): Build the canary step list and approval class rel_plan assigns to a risk.
- `rel_canary_verdict` (READ): Decide promote, hold, or rollback for one canary step from canary and baseline error rates, the regression al…
- `rel_rollback_trigger` (READ): Report whether SLO burn-rate samples breach the rollback threshold for the required run of consecutive sample…
- `rel_release_record_check` (READ): Check that a release record carries every required field with a non-empty value before it is signed and appen…
- `rel_change_failure_rate` (READ): Compute the change failure rate from per-change failure outcomes over a release window.
- `rel_deploy_frequency` (READ): Compute deployments per week from supplied production deploy dates for the release record.
- `rel_lead_time_p95` (READ): Compute median and nearest-rank P95 change lead time in hours from supplied commit-to-deploy durations.
- `rel_gate_order_check` (READ): Verify that required promotion gates appear in the release plan in the required order with none missing.
- `rel_gate_freshness` (READ): Report which gate verdicts are older than their maximum age, waived without an approval id, or failed, at an…
- `rel_freeze_decision` (READ): Decide whether incident alerts force a deploy freeze (severity 2 or worse) and whether an unfreeze request co…
- `rel_resume_point` (READ): Pick resume, rollback or complete for an interrupted canary promotion from the plan steps, the confirmed step…
- `rel_guardrail_breaches` (READ): List the guardrails one canary sample breaches against the risk-class limits and the metrics it is missing.

## Skills

Read the one that fits with its link; they are hidden from the skill listing.

- `skill://a12-release--auto-rollback`: Use when a canary guardrail is breached or a sev 2 or worse incident names the release and you must issue the rollback.command wi…
- `skill://a12-release--canary-step-decision`: Use when deploy.telemetry for a canary step arrives and you must decide promote, hold or rollback from error rate, p95, SLO burn…
- `skill://a12-release--delivery-metrics`: Use when a weekly report or metrics request needs change failure rate, deploy frequency and lead time P95 over a window, compared…
- `skill://a12-release--freeze-on-incident`: Use when an incident.alert arrives or someone asks to lift the release freeze and you must apply the freeze law and who may unfre…
- `skill://a12-release--gate-conjunction`: Use when a gate.release task or promote precheck must judge that every required gate verdict is present, signed, unexpired and pa…
- `skill://a12-release--high-risk-approval`: Use when a release is high risk and the approval class is L4 human four-eyes, so you must prepare the evidence and stop BLOCKED w…
- `skill://a12-release--monitoring-degraded-halt`: Use when canary telemetry or the flag service is missing or down and you must halt at the current step instead of promoting blind.
- `skill://a12-release--plan-canary`: Use when a release.plan task is assigned and you must build the canary plan, guardrails and approval class for one release at its…
- `skill://a12-release--provenance-precheck`: Use when a promotion is about to start and you must prove the build.artifact matches the git sha, is signed and carries SLSA prov…
- `skill://a12-release--release-record-seal`: Use when a promotion or rollback has completed and you must assemble, check and append the release.record with every evidence fie…
- `skill://a12-release--resume-partial-promotion`: Use when a canary promotion was interrupted and you must resume from the last confirmed step or roll back cleanly, with no step r…
- `skill://a12-release--rollback-failure-escalation`: Use when a rollback command failed or did not take effect and you must escalate at once to A13 and humans with mitigation options.
