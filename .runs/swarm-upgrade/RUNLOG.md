# Swarm Upgrade Program (SWU-1..SWU-10) — RUNLOG

- Launched: 2026-12-08 ~05:19 AEDT, owner brief in chat (gsd-poteto, 10 enhancements).
- Execution model (standing owner law): Muse sessions code; workplace is the VPS;
  worktree `/root/wt/swarm-upgrade`, branch `feat/swarm-upgrade-program`, from
  origin/main `f6de8a2f8939fa06683b8a69c236ab398cca6a4b` of swcstudiospace/swarm.
  NOT Omp, NOT local clones.
- Program text: `~/workspace/swarm-upgrade-program.txt` (owner's copyable artefact);
  working copy `.runs/swarm-upgrade/PROGRAM.txt` in this worktree.
- Ship rule: PR per coherent enhancement; Muse Code Review GENUINE 5/5 + ALL CI
  green before merge; Greptile skipped (standing policy). Built / wired / live
  stated separately in every claim.
- Tracking: Linear project + milestone + SWU issues/sub-issues, mirrored in Notion
  (Agent Task Graph). Ids recorded in TRACKING.md as materialised.

## Phase 0 — forensic findings (verified 2026-12-08, commands on the VPS)

1. origin/main = f6de8a2. Landed on main: Prompt 2 (10 phases), 2B (W1–W8),
   2C (X1–X10), FSM SW-1..SW-10 (PRs #96–#111; SW-10 closeout #111 cites the
   F5 hash), and — contrary to the brief's "2D unsubmitted" note — the
   Specialisation program SP-1..SP-10 (PRs #112 sp/v25-profiles, #113, #114).
   2D is therefore ABSORBED as landed prior art, not re-run; this program
   targets what those landings left unbuilt, minimal or local-only.
2. WORKPOOL HONESTY (owner-facing): the codebase has NO workpool object.
   `grep -ri workpool` = 8 hits, all the Omp-session phrase "workpool child"
   (omp/skills/swarm-orchestrate/SKILL.md, scripts/_write_skills.py, one test)
   + one line in docs/graph-intake.md. Engine-side, `swarm/telemetry.py`
   projects a run as a single pool record (pool_id == correlation_id,
   ~line 472–509); parallelism is scheduler waves over taskstore tasks.
   The owner's described capability (decompose -> subtasks -> concurrent
   parallel execution, tracked) does not exist as a mechanism. SWU-1 builds it
   as a named layer evolving the wave scheduler.
3. Workbook pre-flight is opt-in, not enforced: scripts/orch_plan.py resolves
   workbook refs (`resolve_workbook_ref`, `required_workbooks` brief header);
   SW-8 made steps contract citizens; nothing in dispatch refuses tool-bearing
   work before a workbook pre-flight opens. -> SWU-2.
4. Anda Brain: zero Swarm-side presence. `grep -rn anda swarm/` yields only
   false positives (standalone/mandatory/demand). Substrate's Nexus is the
   access path (substrate PR #291 merged; its Wave B wiring + production
   redeploy are Substrate's program — WS2 of the connection program is
   deployment-blocked on that redeploy). -> SWU-3, built/wired vs live stated.
5. SP-2/SP-6 fabric fallbacks are local by their own headers:
   profiles/pstack.py — verdict cache "degrades to a local dict fallback
   (backend == local-fallback)"; lane lessons profile-local, "the governed
   substrate write in lane_lessons.offer is not used". -> SWU-4.
6. Confidence routes nothing: `grep -rn confidence swarm/*.py` = handover
   verification schema only. -> SWU-5.
7. Realm lanes: swarm/realm.py header states exec_in_sandbox "is NOT wired
   into the interactive session spawn in this slice. Wiring into the session
   spawn is the UAT step." Seams verified = Realm MCP (exec/read/write/list/
   status/retry, stdio JSON-RPC) + realm CLI; RealmAcpTransport /
   OpenShellProvider do not exist (header says so; consistent with 2B). -> SWU-6.
8. Engine: swarm/engine_defaults.py (SP-7) makes every Route.default a cited
   decision; NO route defaults to "rust" (grep of engine_defaults.py: "rust"
   appears only in prose). CI builds gsd_engine (ci.yml: cargo build
   -p gsd-adapter --bin gsd_engine --release) + scripts/check_engine_binary.py
   freshness gate; on the host, target/release/gsd_engine does not exist and
   no stable install path exists. _native.abi3.so present in the main checkout
   (copied into this worktree for local pytest; gitignored, SO-IGNORED
   verified). The effects-stay-Python law stands (SW-1). -> SWU-7.
9. live.json: the 2026-11-27 fossil was overwritten by the TaskStore observer
   during WS3's proof run (now 992 bytes, correlation
   muse-ws3-20261208-proof1, seq 915, state completed). SP-8's derive-on-read
   stands. Not a programme item.
10. .planning/STATE.md in the main checkout is STILL the 2026-11-28 v2.4
    fossil (verified head of file). .planning/ is gitignored on current main
    (git check-ignore confirms; git ls-files .planning is empty). SP-9
    machinery (swarm/self_host.py, project_state.py) exists but was never run
    to regenerate it. -> SWU-10(b).
11. WS3 RECONCILIATION (connection program, ~/workspace/ussr-integration/
    RUNLOG.md Wave B): WS3 is COMPLETE (2026-12-08) — custom.swarm admits
    swarm_dispatch / swarm_transition / swarm_ingest after schema review;
    proof run MWS3-audit completed end-to-end in the Task Store. Not
    mid-flight; nothing to sequence behind. This program builds on the
    binding (its Swarm-side depth — gates/assignment remain signed/A01-only
    by design) and does not duplicate it.
12. Host constraint: `df -h /` = 387G, 378G used, 8.7G free (98%) — below the
    cargo-freeze-guard 10 GiB threshold. Local cargo builds avoided; Rust
    verification rides CI. Python suite runs locally with the copied .so.
13. Review caller: .github/workflows/muse-review.yml pins REVIEWER_REF
    8ab7e8df7fa8b5919ceed64c6638de7e48e0e3c1 (current Bot driver) — the
    CI-wait-for-green behaviour is in that driver per the owner's ruling;
    the alignment repair (workspace-trust) is the parent's parallel work.
14. Baseline pytest (pristine origin/main, worktree, native .so present):
    started 2026-12-08 ~05:2x AEDT in background on the VPS
    (/tmp/swarm-baseline-pytest.log) — result recorded below when it lands.

## Design decisions (Phase 0, GSD discuss layer — recorded, not asked)

- D1: The 10 enhancements are SWU-1..SWU-10 as written in PROGRAM.txt §3.
  2D's SP items are prior art; SWU items target verified gaps only.
- D2: Workpool = evolution of the wave scheduler (pool owns lanes/waves),
  not a parallel second scheduler. One execution truth: the taskstore.
- D3: SWU-3 and SWU-4 build against Substrate's contracts fail-open; their
  SUMMARYs must state built/wired/live separately and name the substrate-side
  dependencies (Nexus enablement, substrate-mcp redeploy) rather than claim
  live status they cannot prove.
- D4: SWU-10 submits NOTHING to Solana devnet. Build-to-the-gate only;
  SPE-45268 (first real submit authorisation) remains the owner's open
  decision and is NOT re-asked by this program.
- D5: No HITL question blocks Phase 0. The owner's brief + standing rules
  decide every design fork above; anything genuinely blocking during
  execution surfaces to the parent immediately (owner's rule).

## Execution log

- 2026-12-08 Phase 0: forensic (above), program text written, this RUNLOG
  opened. Tracking materialisation + SWU-1 plan follow.

## Execution log — SWU-1 part 1 (2026-12-08, ~05:40–06:20 AEDT)

- Tracking materialised: P-SPE-13 + milestone + SWU-1..10 (SPE-46130, 46131,
  46135, 46139, 46143, 46147, 46151, 46155, 46159, 46163) + 30 sub-issues
  (SPE-46132..46166 ranges + SWU-1's SPE-46167..46169). Notion mirror: program
  page 42fbc1a0-c7ae-8116-b0d9-e9431e61cfa0 created; issue/sub pages via
  /tmp/swu/notion_mirror.py (ids land in /tmp/swu/notion.json).
- WORKTREE MOVED: /root/wt/swarm-upgrade -> /root/src/repos/swarm-upgrade-wt.
  Reason: the muse CLI trust store (~/.config/muse/trust.json) only trusted
  /root/src/repos paths; the review-gate local reproduction (below) requires a
  trusted workspace root. A scoped trust entry for the new worktree path was
  added to trust.json (decision "trusted", same shape as the operator's own
  entries) — recorded here per the workaround rule.
- PR #120 opened (branch swu/swu-1-workpool-object): swarm/workpool.py (FSM +
  record), taskstore workpools/workpool_transitions + methods, loop_contract
  swarm.workpool table + regenerated registry, tests/test_workpool.py.
  Local battery before push: 7 test files exit 0; ruff clean.
- GATE WORKAROUND USES (the CI review check is broken by the known defect —
  run 47892231448 failed in 1m5s, child died pre-scoring):
  1. Local reproduction with the PINNED reviewer (8ab7e8df) failed locally too:
     first workspace-untrusted, then — after the trust grant — "model did not
     reach a terminal state within 1 step(s)": the swarm AGENTS.md is 102 KB,
     over the 64 KB subagent startup-context limit, and 166 skills load; the
     single-step child starves. This is the defect ultrathink PR #450 fixes.
  2. Local reproduction with the FIXED reviewer (b36bc9d8, PR #450's code —
     empty preset + step budget), same reviewer model
     muse-spark-1.3-contributor, same fail-closed OAuth path, exact PR diff:
     head 77df4e1 -> completed, 5/5, no comments.
  3. Main moved meanwhile (serde fix #121, 1335257): PR rebased onto new main
     (head 42298d88) and re-reviewed -> completed, 4/5, two findings (raw
     ValueError escaping enum coercions in next_state / transition_workpool /
     from_row). Fixed at the root (typed E-CONTRACT/E-INPUT) + pinning tests;
     fix commit 48ba701a. Round 3 re-review on 48ba701a: see next entry.
- CI on the rebased head: the supply-chain failure was RUSTSEC-2026-0649/0650,
  pre-existing on main and fixed by #121 — the rebase picks the fix up.

## Execution log — SWU-1 part 1, CI + review close-out (2026-12-08 ~06:20–07:10 AEDT)

- Review round 3 (head 48ba701a, after the ValueError fix): genuine 5/5,
  no comments (local reproduction, fixed reviewer b36bc9d8).
- CI run 47897404068 on 48ba701a: PASS browser, clippy, install-and-gate,
  parity-rust (17m6s), scheduler (13m1s), supply-chain (serde fix #121
  confirmed working), wheel. FAIL: (a) Ultrathink Muse Review — the known
  gate defect, no score, replaced by the local genuine 5/5 above;
  (b) rust (33m50s) — gsd-adapter/gsd-sandbox sandbox_engine tests: the
  guest built by the pinned toolchain does not verify against the committed
  pin crates/gsd-sandbox/guest-module.sha256 (849f57f5...); every
  verified-guest test fails, every pin-mismatch-failover test passes.
  PRE-EXISTING: ci.yml has failed on main's last 4 runs (f6de8a2 and
  1335257 included), rust job red on main. PR #120 touches no Rust/WASM.
  Repair = rebuild guest under toolchain 1.98.1 + re-pin (SWU-7 territory;
  needs a build to obtain the true digest — VPS disk blocks local cargo).
  (c) test (43m30s): 2 failed / 21768 passed — one is MY guard-seam pin
  (test_table_ids_still_pinned_and_versions_match; the pin's purpose is to
  force deliberate updates) and one is pre-existing
  (test_ci_workflows muse-review.yml policy; reproduced failing on a
  pristine origin/main worktree, receipt /tmp/maincheck.log on the VPS).
- Guard pin updated (swarm.workpool v1 added to the pinned tuple/dict),
  commit 2fea05e8; the four affected test files pass locally (59 tests).
  Review round 4 on the new head 2fea05e8: genuine 5/5, no comments.
  Fresh CI run 47905969895 in flight at report time; expected shape: all
  green except the review check (defect), rust (pre-existing guest pin),
  and the test job's single pre-existing muse-review.yml failure.
- MERGE HELD for a parent/owner decision: merging over (b)+(c-pre-existing)
  is a documented-exception call above this session's authority (the brief
  sanctions only the review-defect workaround). Recommendation in the
  boundary report: approve the exception for #120 (every PR-caused check is
  green; both reds are main's own, with receipts), or sequence a guest
  re-pin repair PR first — which also unblocks every later SWU PR.
- Notion mirror COMPLETE: 41 pages (program + 10 issues + 30 sub-issues),
  Sub-Items relations linked; page map in .runs/swarm-upgrade/notion-pages.json.
- Baseline full-suite pytest on pristine main (started Phase 0) still
  running on the loaded host at last check; CI receipts supersede it.
- SWU-1 sub-issue (a) SPE-46167 is the part-1 scope; it closes when #120 merges.

## SWU-1 part 1 — PR #120 RE-VERIFICATION after main moved (2026-12-08)
- Ground moved since the hold: PR #121 (serde_json 1.0.154 -> 1.0.157,
  RUSTSEC-2026-0649/0650) merged 1335257; PR #122 re-pinned the sandbox
  guest digest, merged e61d397. The guest re-pin repair proposed as
  SWU-1's unblocking step already happened as a side effect of the
  RustSec fix.
- PR #120 branch swu/swu-1-workpool-object REBASED onto origin/main
  e61d397: 2fea05e8 -> 129d107, zero conflicts (the 3 programme commits
  replayed clean; no file content changed). Force-pushed with lease.
- CI on final head 129d107 (ci run 47912297129, wheel run 47912296889):
  browser PASS, clippy PASS, parity-rust PASS, rust PASS (42m26s —
  the guest-pin red is GONE), scheduler PASS, supply-chain PASS,
  wheel + install-and-gate PASS. Ultrathink Muse Review check
  (run 47912297131) concluded success on this head.
- SOLE REMAINING RED: test job — 1 failed / 21773 passed / 314 skipped:
  tests/test_ci_workflows.py::test_real_workflow_passes_the_policy
  [muse-review.yml] (4 policy violations against swarm's own
  muse-review.yml; first: top-level permissions must equal
  {contents: read}).
- PRE-EXISTING, receipted: main's own latest ci run on e61d397
  (47904312304) fails the SAME single test with the SAME assertion;
  every other job green there too. PR #120 touches no workflow file.
  The old head's second failure (my guard-seam pin) is gone — the pin
  update rides in the rebased commits, as designed.
- Caller pin note: swarm's muse-review.yml still pins REVIEWER_REF
  8ab7e8df (gate-branch Bot-cutover driver). It has NOT advanced since
  ultrathink PR #455 landed the review programme on ultrathink main
  (owner-directed merge, squash 086123d2). Pin advancement is a
  separate deliberate bump, out of this re-verification's scope.
- DECISION NARROWED: PR #120 was NOT merged (no merge over red without
  the operator's exception call). The exception question is now a
  single named pre-existing failure — the muse-review.yml policy test
  on main — with the genuine 5/5 (recorded local-review workaround,
  identical diff) standing. SPE-46167 stays open until #120 merges.

## SWU-1 part 1 — PR #120 RE-VERIFICATION after main moved (2026-12-08)
- Ground moved since the hold: PR #121 (serde_json 1.0.154 -> 1.0.157,
  RUSTSEC-2026-0649/0650) merged 1335257; PR #122 re-pinned the sandbox
  guest digest, merged e61d397. The guest re-pin repair proposed as
  SWU-1's unblocking step already happened as a side effect of the
  RustSec fix.
- PR #120 branch swu/swu-1-workpool-object REBASED onto origin/main
  e61d397: 2fea05e8 -> 129d107, zero conflicts (the 3 programme commits
  replayed clean; no file content changed). Force-pushed with lease.
- CI on final head 129d107 (ci run 47912297129, wheel run 47912296889):
  browser PASS, clippy PASS, parity-rust PASS, rust PASS (42m26s —
  the guest-pin red is GONE), scheduler PASS, supply-chain PASS,
  wheel + install-and-gate PASS. Ultrathink Muse Review check
  (run 47912297131) concluded success on this head.
- SOLE REMAINING RED: test job — 1 failed / 21773 passed / 314 skipped:
  tests/test_ci_workflows.py::test_real_workflow_passes_the_policy
  [muse-review.yml] (4 policy violations against swarm's own
  muse-review.yml; first: top-level permissions must equal
  {contents: read}).
- PRE-EXISTING, receipted: main's own latest ci run on e61d397
  (47904312304) fails the SAME single test with the SAME assertion;
  every other job green there too. PR #120 touches no workflow file.
  The old head's second failure (the guard-seam pin) is gone — the pin
  update rides in the rebased commits, as designed.
- Caller pin note: swarm's muse-review.yml still pins REVIEWER_REF
  8ab7e8df (gate-branch Bot-cutover driver). It has NOT advanced since
  ultrathink PR #455 landed the review programme on ultrathink main
  (owner-directed merge, squash 086123d2). Pin advancement is a
  separate deliberate bump, out of this re-verification's scope.
- DECISION NARROWED: PR #120 was NOT merged (no merge over red without
  the operator's exception call). The exception question is now a
  single named pre-existing failure — the muse-review.yml policy test
  on main — with the genuine 5/5 (recorded local-review workaround,
  identical diff) standing. SPE-46167 stays open until #120 merges.

## SWU-1 - workflow-policy fix landed via PR #123; PR #120 merged (2026-12-08)
- PR #120 FINAL STATE: MERGED by muse-code-review[bot]
  2026-12-07T20:32:22Z, merge commit 82fb5e7 - the SWU-1 workpool
  content is on main. The merge landed during the re-verification
  window under the then-pinned driver (REVIEWER_REF 8ab7e8df); the
  policy red remained on main after it (ci run 47912558893 on 82fb5e7:
  failure, the same single policy test). The closing condition recorded
  for SPE-46167 (#120 merges) is met.
- THE FIX (owner-directed 2026-12-08, "can you fix this?"): the 4
  policy violations fixed at the root in swarm's installed caller,
  folded into PR #123 (the caller-sync PR) as commit 32f9635; the full
  record is in the PR #123 body. World determination: the policy is
  swarm repo law, not org law (the test governs swarm's own ci.yml /
  wheel.yml conventions; substrate and realm carry no such test and
  merged the same template byte-identical). The org template is
  unchanged; swarm's installed caller now deliberately diverges from
  it (md5 6ad3c3995f3a45e350dbdd232566f5c0 vs template
  b1ab73b4670a22b023a58574d6b44d37) by four named deltas, recorded in
  the caller file's header so a future template sync re-applies them:
  (1) top-level permissions exactly {contents: read} (the job
  re-declares its write grants; no capability lost); (2) job timeout
  360 -> 120 (swarm's universal cap; the fix loop stays
  convergence-bounded); (3) the fork-PR guard; (4) the job opens with
  checkout + scripts/ci_host_facts.sh, Resolve and the pinned-head
  checkout follow as steps 2 and 3.
- LOCAL RECEIPTS: tests/test_ci_workflows.py 25 passed (mutation
  tests included; the test file is untouched, no rule weakened).
  actionlint finding set identical to the pre-change file.
- PR #123 MERGED by muse-code-review[bot] 2026-12-08T00:39:40Z,
  merge commit 2c91b54: genuine 5/5, round 1, 0 findings; full CI
  green on head 32f9635 (test, rust, clippy, parity-rust, browser,
  supply-chain, wheel, install-and-gate, scheduler all success);
  merge tree identical to the CI-green branch tree. The run is the
  live proof of the aligned caller: opener checkout, host facts,
  Resolve and pinned-head checkout all succeeded; the newly pinned
  driver (REVIEWER_REF 9925625c) waited out the full CI and
  auto-merge completed with no hand touch.
- Swarm main's muse-review.yml is now the policy-compliant caller.
  The pre-existing policy red on main is extinguished at the root.
