# Requirements Spec — T5059-req Enterprise Patterns, GSD Traceability, Graph Engineering and Self-Improving Swarm (req.spec)

Status: VALIDATED for downstream architecture. Task result state is IN_REVIEW; VALIDATED denotes the publish-gate marker defined in `a02-requirements--publish-gate`.

## Scope

The program shall provide 1 versioned catalog of programming patterns for every codebase with 1 owner and 1 review record per entry and 0 high-severity violations remaining across 1 conformance scan. Outstanding GSD phases shall be created as Linear issues with sub-issues from 1 Notion program page each with 0 duplicate titles and 0 orphaned sub-issues. Task graphs shall show ready order, stalled nodes and owner for every node with 0 violations and 0 stalled tasks unreported. One shared shelf of approved tools searchable by every agent shall hold 1 catalog row per capability with 0 duplicate rows and 0 duplicate requests. Every session with 0 matching tools shall be captured as 1 improvement proposal with 1 session link and 0 dangling links. Every proposed tool and every new agent shall be reviewed for quality and safety and evidence before activation with 0 activations without 1 approval record and promotion refused on 1 high-severity finding.

This tranche extends US-1..US-36 with US-37..US-42. It does not renumber any existing identifier. Python remains the default engine on every route. Active worker count holds at 30 with 0 spawns beyond the cap.

## Assumptions

- Outstanding GSD phases total 12. Evidence: prior spec T6dc4-req assumptions and docs/requirements/traceability.md US-25..US-26 AC-49..AC-52.
- Concurrency cap totals 30 workers per session. Evidence: prior tranche AC-59..AC-60, AC-70, AC-78.
- Pattern catalog and tool shelf share 1 register-row pattern with 1 owner and 1 test record from US-33. Evidence: docs/requirements/stories.md US-33 and docs/acceptance.md AC-65..AC-66.
- No regulated data appears in the brief. Evidence: req_pii_scan returned found [] has_pii false regimes_hint [].
- Ambiguity of the brief is bounded. Evidence: req_ambiguity_scan score 0.125 sentence_count 8 flagged 1 terms ["some"] needs_clarification false.

## Prioritization

Method returned by req_wsjf_rank is MOSCOW for 6 stories, ranked supplementary only. Must: US-37 pattern catalog, US-38 GSD Linear/Notion sync, US-39 graph visibility, US-40 shared shelf, US-41 session-to-proposal capture, US-42 governance gate. Should: zero items cut from the tranche. Input values came from brief quotes only; zero values were invented. Cut-line decision rests with a human if the budget ceiling is exceeded.

## Traceability

Each of the 6 stories links to 2 acceptance criteria and each of the 5 NFRs links to 1 verifier check. Coverage totals 11 requirements with 11 covered and meets_target true via req_traceability_coverage. Link file: docs/requirements/traceability.md. NFR detail: docs/requirements/nfr.md. New tranche adds 12 criteria (AC-73..AC-84) to the existing 72 criteria for 84 criteria in docs/acceptance.md.

## Evidence

- Per-story INVEST score 6 with zero failed checks for US-37..US-42 (6 calls).
- Duplicate scan across 6 new stories: pair_count 0; plus 6 new + 4 closest existing: pair_count 0 at threshold 0.6.
- Structure scan: req_gwt_check criteria 12 missing_gwt 0.
- Testability: req_criteria_testability total 12 automated 12 manual_only 0 manual_ratio 0 unmeasurable_ids [].
- NFR categories present: a11y, compliance, i18n, perf, security with 1.0 coverage and complete true via req_nfr_coverage. NFR wording scan score 0 needs_clarification false.
- Lint: python3 scripts/req_lint.py status ok verdict pass criteria 84 findings 0. bun scripts/ts/req_lint.ts status ok verdict pass criteria 84 findings 0. Cross-check shared_verdict returned pass with severities [].
- Cleaned brief: docs/requirements/brief-T5059-req.md. Stories: docs/requirements/stories.md append T5059-req. Criteria: docs/acceptance.md append T5059-req.
