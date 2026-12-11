# Requirements Spec — Tb26b-req Enterprise Pattern Discipline, Tracker Mirrors and Graph Engineering (req.spec)

Status: VALIDATED for downstream architecture. Task result state is IN_REVIEW; VALIDATED denotes the publish-gate marker defined in `a02-requirements--publish-gate`.

## Scope

The program shall mirror the 12 outstanding milestone phases as 12 Linear issues and 12 Notion program pages. Each phase sub-issue shall link to exactly 1 parent issue with 0 orphaned sub-issues. Locked dependency manifests shall be checked on every merge with 0 lock drift findings and 1 deny verdict recorded. Pattern rule violations shall block promotion until the count reaches 0. The scheduler shall report 4 ready tasks at run start with 0 stalled tasks present. Ready order shall be recomputed after each completion with 0 stalls and the worker cap holding at 30.

Python remains the default engine on every route. Rust remains per-route opt-in. PyO3 expansion holds beyond the existing 18 exports. Automatic retry remains off until a per-tool inventory records eligibility for that tool. GSD autonomous execution remains out of scope for this tranche; this spec covers tracker mirrors for existing phases only.

## Assumptions

- Outstanding phases total 12. Evidence: `.planning/STATE.md` frontmatter (`total_phases: 18`, `completed_phases: 6`, `current_phase: 14.4`) and the 12 incomplete phases list at `2026-11-03` (`6, 7, 8, 9, 11, 12, 13, 14, 14.1, 14.4, 14.6, 15`).
- Concurrency cap totals 30 workers per session with per-run default 4. Evidence: `docs/GOAL.md` pool of 30 section and `DECISIONS.md` D2.
- The binding inventory totals 394 principal entries with 18 bound symbols and 376 gaps. Evidence: `docs/requirements/spec-T74c2-req.md` assumptions and `docs/inventory.md` 18 exports section.
- Linear free issue limit reached on 2026-10-23. Evidence: `.planning/STATE.md` autonomous run record kickoff line. A limit refusal records as a tracker gap.
- No regulated data appears in the brief. Evidence: tool call `req_pii_scan` returned `found: []`, `has_pii: false`, `regimes_hint: []`.

## Prioritization

Prioritization method for the new tranche is MoSCoW. WSJF input values from stakeholders remain absent; zero values were invented. Must: US-25 tracker mirrors, US-26 parent links, US-27 locked manifests, US-28 violation gate, US-29 scheduler ready work, US-30 ready order recomputation. Should: zero items cut from the tranche. Cut-line decision rests with a human if the budget ceiling is exceeded.

## Traceability

Each of the 6 stories links to 2 acceptance criteria and each of the 5 NFRs links to 1 verifier check. Coverage totals 11 requirements with 11 covered. Link file: `docs/requirements/traceability.md`. NFR detail: `docs/requirements/nfr.md`. New tranche adds 12 criteria to the existing 48 criteria for 60 criteria in `docs/acceptance.md`.

## Evidence

- Per-story INVEST score 6 with zero failed checks.
- Duplicate scan across 30 stories: pair_count 0.
- Structure scan: 12 new criteria with zero missing Given/When/Then blocks.
- Testability: 12 automated criteria with zero manual-only criteria.
- NFR categories present: a11y, compliance, i18n, perf, security with 1.0 coverage.
- Lint: `python3 scripts/req_lint.py` status ok with verdict pass and zero findings. `bun scripts/ts/req_lint.ts` verdict pass with zero findings. Cross-check `shared_verdict` returned pass.
