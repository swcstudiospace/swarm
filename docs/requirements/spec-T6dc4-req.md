# Requirements Spec — T6dc4-req Self-Improving Swarm with Tool Creator (req.spec)

Status: VALIDATED for downstream architecture. Task result state is IN_REVIEW; VALIDATED denotes the publish-gate marker defined in `a02-requirements--publish-gate`.

## Scope

The program shall provide 1 tool creator reachable by each of 30 agents with 1 verdict record per missing-capability request and 0 lost requests. Every session with 0 matching tools shall be listed as 1 gap record with 0 uncounted gaps. Each new capability shall be entered in the register with 1 owner and 1 test record and 0 missing owners. Each existing capability revision shall record 0 regressions with 1 improvement record. One new agent for 1 domain shall carry 1 capability set and 1 owner record with 0 spawns beyond 30 workers. Each creator run shall be gated on 0 high-severity findings with 1 approval record.

Python remains the default engine on every route. Rust remains per-route opt-in. The native export count holds at 18. Automatic retry remains off until a per-tool inventory records eligibility for that tool. GSD autonomous execution remains out of scope for this tranche; this spec covers the creator for existing phases only. Active worker count holds at 30 with 0 spawns beyond the cap.

## Assumptions

- Outstanding phases total 12. Evidence: `.planning/STATE.md` frontmatter (`total_phases: 18`, `completed_phases: 6`, `current_phase: 14.4`) and the 12 incomplete phases list at `2026-11-03` (`6, 7, 8, 9, 11, 12, 13, 14, 14.1, 14.4, 14.6, 15`).
- Concurrency cap totals 30 workers per session with per-run default 4. Evidence: `docs/GOAL.md` pool of 30 section and `DECISIONS.md` D2.
- The binding inventory totals 394 principal entries with 18 bound symbols and 376 gaps. Evidence: `docs/requirements/spec-T74c2-req.md` assumptions and `docs/inventory.md` 18 exports section.
- The register totals 30 agents with 1 capability range row per agent in `agents.json` (10 to 15 tools per agent). Evidence: `agents.json` `capability_policy` min 10 max 15 enforce true.
- Linear free issue limit reached on 2026-10-23. Evidence: `.planning/STATE.md` autonomous run record kickoff line. A limit refusal records as a tracker gap.
- No regulated data appears in the brief. Evidence: tool call `req_pii_scan` returned `found: []`, `has_pii: false`, `regimes_hint: []`.

## Prioritization

Prioritization method for the new tranche is MoSCoW. WSJF input values from stakeholders remain absent; zero values were invented. Must: US-31 creator reachability, US-32 gap listing, US-33 register entry, US-34 revision record, US-35 specialist ownership, US-36 creator gate. Should: zero items cut from the tranche. Cut-line decision rests with a human if the budget ceiling is exceeded.

## Traceability

Each of the 6 stories links to 2 acceptance criteria and each of the 5 NFRs links to 1 verifier check. Coverage totals 11 requirements with 11 covered. Link file: `docs/requirements/traceability.md`. NFR detail: `docs/requirements/nfr.md`. New tranche adds 12 criteria to the existing 60 criteria for 72 criteria in `docs/acceptance.md`.

## Evidence

- Per-story INVEST score 6 with zero failed checks.
- Duplicate scan across 36 stories: pair_count 0.
- Structure scan: 12 new criteria with zero missing Given/When/Then blocks.
- Testability: 12 automated criteria with zero manual-only criteria.
- NFR categories present: a11y, compliance, i18n, perf, security with 1.0 coverage.
- Lint: `python3 scripts/req_lint.py` status ok with verdict pass and zero findings. `bun scripts/ts/req_lint.ts` verdict pass with zero findings. Cross-check `shared_verdict` returned pass.
