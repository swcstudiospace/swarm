# Cleaned Brief — T6dc4-req (req.spec)

Cleaned copy of the assigned project.brief after PII scan. The scan `req_pii_scan` returned `found: []`, `has_pii: false`, `regimes_hint: []`. The text below is the verbatim `redacted_text` from that tool call and is the only copy of the brief that leaves intake.

> ultrathink orchestrate workflowz Program our codebases code qualiy and programming patterns State-of-the-Art, Best-in-Class, Production-Grade and Enterprise-Ready. Please program Linear Issues and Sub Issues through Notion for GSD-Cores Phases on outstanding Milestones. Please continue working on getting our Swarm up and optimised for Graph Engineering. We need to introduce some intelligence into this swarm as well. Self Improving and self retooling. So we need to create a tool which all agents can access which will create new tools based on our sessions. So as we program we can have improving tools and improving agents. Let's say we lack a tool then the tool creator will create it for an agent or even go as far as creating a new agent for a specific domain

## Stakeholders and constraints quoted from the brief

- "Program our codebases code quality and programming patterns State-of-the-Art, Best-in-Class, Production-Grade and Enterprise-Ready." — quality bar is zero findings on formatting, lint and strict type checks with locked manifests. Evidence: `docs/GOAL.md` quality bar, `INVENTORY.md` section 2 commands.
- "program Linear Issues and Sub Issues through Notion for GSD-Cores Phases on outstanding Milestones" — tracker scope covers Linear issues with sub-issues and Notion program pages mirroring each outstanding milestone phase. Evidence: `.planning/STATE.md` frontmatter (`total_phases: 18`, `completed_phases: 6`, `current_phase: 14.4`) and the 12 incomplete phases list at `2026-11-03` (`6, 7, 8, 9, 11, 12, 13, 14, 14.1, 14.4, 14.6, 15`).
- "continue working on getting our Swarm up and optimised for Graph Engineering" — runtime scope covers scheduler ready work with zero stalls and graph decomposition with explicit predecessors. Evidence: `docs/GOAL.md` pool of 30, `DECISIONS.md` D2 (workflowz is DAG dispatch policy only, no new crates), `docs/requirements/spec-T74c2-req.md` (cap 30, decomposition).
- "We need to introduce some intelligence into this swarm as well. Self Improving and self retooling." — self-improvement scope covers tool and agent improvement driven by session evidence with records per change. Evidence: `docs/inventory.md` 394 principal entries with 18 bound symbols and 376 gaps, `agents.json` `capability_policy` min 10 max 15 tools per agent enforced.
- "So we need to create a tool which all agents can access which will create new tools based on our sessions." — creator scope covers 1 tool creator reachable by each of 30 agents with 1 session record per request. Evidence: `docs/GOAL.md` pool of 30 named roles A01-A30, `docs/inventory.md` out of scope no 31st active worker.
- "Let's say we lack a tool then the tool creator will create it for an agent or even go as far as creating a new agent for a specific domain" — specialist scope covers 1 new agent for 1 domain with 1 capability set and 1 owner record within the cap of 30 active workers. Evidence: `docs/GOAL.md` cap, `DECISIONS.md` D4 Python remains default engine on every route.

## Settled constraints respected

- `DECISIONS.md` D2: workflowz is existing Swarm orchestration (30 agents A01–A30, cap 30 workers per session). No workflowz language, DSL or new crates.
- `DECISIONS.md` D3: performance judged on wall-clock only, no SLO committed. New performance NFR uses wall-clock parity wording with zero divergences, not a latency SLO.
- `DECISIONS.md` D4: Python remains the default engine on every route (`GSD_ENGINE=python`); Rust is per-route opt-in only. Hold PyO3 expansion beyond the existing 18 `swarm._native` exports.
- `DECISIONS.md` D5: no automatic retry until a per-tool idempotency and side-effect inventory exists for that tool.
- `DECISIONS.md` D6: gsd-autonomous execution stays out of scope for this tranche. This spec covers tracker mirrors for existing phases only and adds no milestone-phase planning or closeout execution.
- `docs/inventory.md` 18 exports: no new native export is authorized by this spec; the creator registers Python and shared capability rows.
- `agents.json` `capability_policy`: 10 to 15 tools per agent enforced. A new agent starts with 1 owner record and 1 capability set within that range.

## Ambiguity measurement

- Brief: `req_ambiguity_scan` score 0.125, `sentence_count` 8, `flagged_sentences` 1, `terms` ["some"], `needs_clarification` false.
- Cleaned spec prose and new NFR targets: `req_ambiguity_scan` score 0 with zero flagged sentences, `needs_clarification` false.

## Open questions

- Stakeholder ranking values for WSJF are absent from `inputs[]`. The spec uses MoSCoW labels for the new tranche and records WSJF as pending stakeholder input. No equal-rank stakeholder conflict exists in this assignment.
