# Requirements Spec — Te0e1-req Enterprise Patterns, GSD Traceability, Graph Engineering and Self-Improving Swarm (req.spec)

Status: VALIDATED for downstream architecture. Task result state is IN_REVIEW; VALIDATED denotes the publish-gate marker defined in `a02-requirements--publish-gate`.

## Scope

The program shall provide 1 versioned catalog of programming patterns for every codebase with 1 owner and 1 review record per entry and 0 high-severity violations remaining across 1 conformance scan. Outstanding GSD phases shall be created as Linear issues with sub-issues from 1 Notion program page each with 0 duplicate titles and 0 orphaned sub-issues. Task graphs shall show ready order, stalled nodes and owner for every node with 0 violations and 0 stalled tasks unreported. One shared shelf of approved tools searchable by every agent shall hold 1 catalog row per capability with 0 duplicate rows and 0 duplicate requests. Every session with 0 matching tools shall be captured as 1 improvement proposal with 1 session link and 0 dangling links. Every proposed tool and every new agent shall be reviewed for quality, safety and evidence before activation with 0 high-severity findings promoted.

This tranche re-validates US-37..US-42 (AC-73..AC-84, NFR-P6/NFR-S6/NFR-A4/NFR-I4/NFR-C4) for the Te0e1-req brief. The brief restates the intent validated in spec-Te303-req / spec-T5059-req. IDs stay stable and no renumbering occurs. Python remains the default engine on every route. Active worker count holds at 30 with 0 spawns beyond the cap.

## Assumptions
- Outstanding GSD phases total 12. Evidence: prior spec T6dc4-req assumptions and docs/requirements/traceability.md US-25..US-26 AC-49..AC-52.
- Concurrency cap totals 30 workers per session. Evidence: prior tranche AC-59..AC-60, AC-70, AC-78.
- Pattern catalog and tool shelf share 1 register-row pattern with 1 owner and 1 test record from US-33. Evidence: docs/requirements/stories.md US-33 and docs/acceptance.md AC-65..AC-66.
- No regulated data appears in the brief. Evidence: req_pii_scan returned found [] has_pii false regimes_hint [].
- Ambiguity of the brief is bounded. Evidence: req_ambiguity_scan score 0 sentence_count 8 flagged 0 terms [] needs_clarification false.
- WSJF values are stakeholder-derived ordering inputs only. Evidence: req_wsjf_rank returned method MOSCOW for 6 stories; zero business values invented beyond brief sequence.

## Prioritization
Method returned by req_wsjf_rank is MOSCOW for 6 stories, ranked supplementary only. Must: US-37 pattern catalog, US-38 GSD Linear/Notion sync, US-39 graph visibility, US-40 shared shelf, US-41 session-to-proposal capture, US-42 governance gate. Should: zero items cut from the tranche. WSJF order (US-40, US-38, US-42, US-37, US-39, US-41) is supplementary; MOSCOW labels govern. Cut-line decision rests with a human if the budget ceiling is exceeded.

## Traceability
Each of the 6 stories links to 2 acceptance criteria and each of the 5 NFRs links to 1 verifier check. Coverage totals 11 requirements with 11 covered and meets_target true via req_traceability_coverage. Link file: docs/requirements/traceability.md. NFR detail: docs/requirements/nfr.md. Tranche criteria total 12 (AC-73..AC-84) within 84 criteria in docs/acceptance.md.

## Evidence
- Per-story INVEST score 6 with zero failed checks for US-37..US-42 (6 calls).
- Duplicate scan across US-37..US-42: pair_count 0 at threshold 0.6.
- Structure scan: req_gwt_check criteria 12 missing_gwt 0.
- Testability: req_criteria_testability total 12 automated 12 manual_only 0 manual_ratio 0 unmeasurable_ids [].
- NFR categories present: a11y, compliance, i18n, perf, security with 1.0 coverage and complete true via req_nfr_coverage. NFR wording scan score 0 needs_clarification false.
- Lint: python3 scripts/req_lint.py --file docs/acceptance.md status ok verdict pass criteria 84 findings 0. bun scripts/ts/req_lint.ts --file docs/acceptance.md status ok verdict pass criteria 84 findings 0. Cross-check shared_verdict returned pass with severities [].
- Cleaned brief: docs/requirements/brief-Te0e1-req.md. Stories: docs/requirements/stories.md T5059-req section (reused, stable IDs). Criteria: docs/acceptance.md T5059-req section (reused, stable IDs).

## Stories
- US-37: As a maintainer I want a versioned catalog of programming patterns for every codebase with 1 owner and 1 review record so that developers follow state of the art practices consistently. Estimate: 5.
- US-38: As a delivery lead I want outstanding GSD phases created as Linear issues with sub-issues from 1 Notion program page each so that milestone work stays traceable in both systems. Estimate: 5.
- US-39: As a swarm operator I want task graphs that show ready order and stalled nodes and owner for every node so that graph engineering work stays visible and controllable. Estimate: 5.
- US-40: As an agent I want 1 shared shelf of approved tools searchable by every agent in the swarm so that I reuse a tool instead of requesting a duplicate. Estimate: 3.
- US-41: As a session observer I want every session with 0 matching tools captured as 1 improvement proposal with session evidence so that recurring gaps become buildable tools. Estimate: 5.
- US-42: As a swarm governor I want every proposed tool and every new agent reviewed for quality and safety and evidence before activation so that self improvement strengthens rather than weakens the swarm. Estimate: 5.

## Acceptance Criteria
AC-73..AC-84 as recorded in docs/acceptance.md (12 criteria, all automated, all Given/When/Then, all with measurable numeric outcomes).

## NFRs
- NFR-P6 kind: perf target: p95<100ms for 1 ready-order call with 30 agents verified_by: A08.load
- NFR-S6 kind: security target: 0 credential findings in 1 merge diff verified_by: A10.scan
- NFR-A4 kind: a11y target: 100 percent of new templates meet WCAG 2.2 AA verified_by: A08.check
- NFR-I4 kind: i18n target: 100 percent of user-facing strings in en-US locale verified_by: A08.check
- NFR-C4 kind: compliance target: 0 secrets in spec artifacts verified_by: A10.scan
