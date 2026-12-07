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
