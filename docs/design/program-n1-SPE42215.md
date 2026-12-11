# Program N1 — Verify repo truth vs claims (SPE-42215)

Ref: https://linear.app/swcstudio/issue/SPE-42215/n1-verify-repo-truth-vs-claims  
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 1, node n1 (A02 REQ)  
Contract: one new doc, no code edits, no tracker writes; gates/formatters/tests skipped by assignment.  
Program execution: **as a new milestone after v2.4** (user ruling; see §1). This node designs/verifies only.

Target reads (the only repo evidence for “verified” below): `agents.json`, `Cargo.toml`,
`crates/`, `omp/src/index.ts`, `omp/src/hooks.ts`, `omp/src/guard.ts`, `omp/src/bridge.ts`,
`hooks/user_prompt_submit.py`, `tests/fixtures/classifier_prompts.json`, `swarm/engine_select.py`,
`swarm/_native.pyi`, `.swarm/live.json`, `docs/substrate-leases.md`. Two assignment-supplied
measurements are used as labelled inputs, not re-derived: orchestrator `cargo metadata`
(22 workspace members) and the brief claim list. Every claim not evidenced by the above is
marked **unknown** (§4) and is not asserted anywhere else in this doc.

## 0. Story and acceptance criteria

- **US-42215-1** — As a program reviewer I want repo truth checked against brief claims so that
  the new milestone starts from corrected facts. INVEST: score 6/6 (`req_invest_score`: SUCCESS,
  score 6, failed []). Ambiguity of the criteria text: score 0 (`req_ambiguity_scan`: SUCCESS,
  0 flagged sentences, needs_clarification false).
- **AC-42215-1** — Given a claim in the brief When it is checked against a target-read file
  Then the doc marks it verified, corrected, or unknown with a file and line citation.
- **AC-42215-2** — Given a claim with no evidence in the target reads When the
  verified-vs-claim table is published Then the claim appears in the unknown list and is not
  asserted as fact.
- **AC-42215-3** — Given the program is design-only When this node completes Then the return
  path names the new milestone after v2.4 and no code or tracker write has occurred.

`req_gwt_check` on AC-42215-1..3: SUCCESS, criteria 3, missing_gwt 0. All three criteria are
automated-checkable by inspection of this doc against the cited files (manual_only_pct = 0).

## 1. Settled rulings (do not relitigate)

These are rulings supplied with the assignment. They are decisions, not repo findings; where
the target reads cannot corroborate them they are not re-labelled “verified”.

| # | Ruling | Repo corroboration in target reads |
|---|---|---|
| R1 | Program executes as a **new milestone after v2.4**; this graph is design docs only. | unknown as a repo fact (no v2.4 tag/roadmap in target reads; `git tag` shows `v2.0` in the tail read). Ruling stands on user authority regardless. |
| R2 | **Rust-first read-only route (q2)**: read-only routes prefer the Rust engine when a route is registered and the binary is available; writes keep their never-run-twice semantics. | Consistent with `swarm/engine_select.py:14-17,407-438` (reads fall back on `RUST_FALLBACK_CODES`; writes do not retry). Whether any specific read route is registered today is per-script (see C6). |
| R3 | **Hard-route default: 50 lines / 3 files.** Work above that size hard-routes (to the full milestone path, not the fast path). | unknown in repo (no such threshold found in target reads); applies as a program default from this doc forward. |
| R4 | **Correlation draft (q3)**: the new milestone's work is planned under a drafted correlation before any dispatch. | unknown in repo as a procedure; consistent with correlation-scoped state in `.swarm/live.json:1` (`correlation_id`, `seq`). |

## 2. Verified-vs-claim table

Status key: **verified** = directly evidenced in a target read; **corrected** = brief claim as
stated is contradicted or imprecise and the corrected statement is given; **unknown** = moved
to §4, not asserted.

| # | Brief claim | Status | Repo truth (evidence) |
|---|---|---|---|
| C1 | Capability policy is 10–15, enforced | verified | `agents.json:10-13`: `capability_policy.tools {min:10, max:15, enforce:true}` and identical `skills` block. This is manifest declaration; the enforcing validator was not in target reads (§4). |
| C2 | 30 agents | verified | `agents.json` `agents[]` measures 30 slugs `a01-orchestrator`..`a30-custody-compliance` (A01–A30 incl. A16–A30 specialist seats). Corroborated by `omp/src/guard.ts:16-24`: “The 30 swarm agents (copied from agents.json agents[].slug; guard.test.ts pins the list…)” followed by the same 30 slugs. Test itself not run (skipped by assignment). |
| C3 | Shared baseline is measured at 21 tools / 12 skills — brief list is corrected to the manifest list | corrected | `agents.json:14-51` `shared_baseline.tools` = **21**: `shared_handover_write, shared_handover_read, shared_handover_validate, shared_handover_bundle, shared_handover_verify, shared_handover_receipt, shared_artifact_digest, shared_artifact_check, shared_dod_check, shared_open_findings, shared_attempt_history, shared_lease_state, shared_open_questions, shared_status_report, shared_scratchpad_put, shared_scratchpad_get, shared_escalate, shared_cancel_check, shared_log_emit, shared_route_check, shared_escalation_owner`. `shared_baseline.skills` = **12**: `swarm-cooperative-cancel, swarm-dod-evidence, swarm-escalation-takeover, swarm-handover-emit, swarm-handover-intake, swarm-lease-discipline, swarm-open-questions, swarm-provenance-trust, swarm-rework-intake, swarm-scratchpad-protocol, swarm-self-verify, swarm-status-reporting`. Any brief list differing from these enumerations is superseded. Note: 21 baseline tools > policy max 15 (C1) — baseline and per-agent capability counts are different quantities and must not be summed; how enforcement reconciles them is unknown (§4). `shared_tools` (25 entries, `agents.json` shared_tools array) is a third, distinct list. |
| C4 | Omp chain: extension → bridge → Python scripts | verified | `omp/src/index.ts:31-46,75-120`: factory registers `buildTools(scoped)`, `/swarm` and `/swarm-status` commands, `before_agent_start`, `tool_call` guard, `tool_result`, `session_shutdown` handlers; `SWARM_DISABLED=1` registers nothing (`index.ts:33-35`); default export wires `bridge: runPy` (`index.ts:124`). `omp/src/bridge.ts:16,162-250`: `Script` union = `orch_plan, orch_status, orch_assign, qa_gate, rev_gate, sec_gate, rel_plan, swarm_tool`; `runScript` spawns `python3 <SWARM_ROOT>/scripts/<script>.py … --json` and maps exit 0/1/2. Root resolution: SWARM_ROOT env → package realpath → E-DEP (`bridge.ts:85-92`). |
| C5 | Hook/classifier parity (omp TS vs Python hook) | verified | `omp/src/hooks.ts:13-22,48-56` (`NEGATIVE`, `DISPATCH_MARKER`, QUESTION/TRIVIAL/SDLC regexes, `classifyPrompt`) mirrors `hooks/user_prompt_submit.py:14-30,54-76` (same constants, `re.ASCII` parity note, fail-open, skips `SWARM_CHILD=1`). `tests/fixtures/classifier_prompts.json:1-41` holds the shared positive/negative prompt arrays both sides pin (fixture header in hook docstring, `user_prompt_submit.py:2-5`). Guard decision chain: `omp/src/guard.ts:152,267-299` stages `depth-cap → swarm-state → protected → bash-rules → allow` via `runGuardStages`/`guardToolCall`. |
| C6 | Python vs Rust truth: Python is canonical today; the Rust `gsd_engine` binary route is a strangler seam with **silent Python fallback**; no `gsd_engine` binary ships | verified (binary absence also supplied-measurement-corroborated) | `swarm/engine_select.py:1-34,407-438`: unset/`python` → Python; a default (non-explicit) call returns `None` (= run the Python body) when no route claims the argv, the route default is not `rust`, or the binary is missing/not executable — silently, with no printed refusal. Explicit `GSD_ENGINE=rust` instead refuses E-DEP/E-INPUT (exit 2). Reads fall back on `RUST_FALLBACK_CODES = {E-INTERNAL, E-DEP, E-CAPACITY, E-CONTRACT, E-INPUT}` (`engine_select.py:56`); writes are never run twice (`engine_select.py:15-17`). `RELEASE_BINARY = target/release/gsd_engine` (`engine_select.py:57`): that path does not exist in this checkout (no `target/release/`), and no `[[bin]]`/package named `gsd_engine` exists in `crates/*/Cargo.toml`. Most gate/plan scripts still declare `ENGINE_ROUTES: tuple = ()` (e.g. `scripts/orch_plan.py`, `scripts/qa_gate.py`, `scripts/rev_gate.py` pattern), constructing an ad-hoc route only when `GSD_ENGINE` is non-python; `scripts/orch_status.py` is the exception with a registered `(WRITE_ROUTE, INGEST_ROUTE, READ_ROUTE)` selector. This is fully consistent with ruling R2 being a *direction*, not today's default. |
| C7 | The native Rust surface that *does* exist is the PyO3 extension, and it is mandatory — unlike the binary route | verified | `swarm/_native.pyi:1-10`: stubs for PyO3 extension `swarm._native` (`crates/gsd-python/src/lib.rs`), exposing e.g. `orch_status_invoke`, `sched_*`, `graph_*`, `be_*`, `ChatPool`/`Governor`/`ClaimTable`. `swarm/_native.abi3.so` is present in-tree and `swarm/_native_loader.py:1-20` states the extension “is required for every install… never falls back to pure Python”. Correction to any brief phrasing that conflates the two: “Rust-first” (R2) concerns the optional `gsd_engine` binary; the PyO3 extension is already load-bearing and fail-closed. |
| C8 | Crate count is 22 | corrected → resolved as: **22 workspace members**; 25 crate directories on disk | `Cargo.toml:3-28`: `members` lists exactly 22 (`gsd-runtime, gsd-proto, gsd-serde, gsd-pool, gsd-scheduler, gsd-governor, gsd-observability, gsd-security, gsd-nexus, gsd-failure, gsd-state, gsd-adapter, gsd-sandbox, gsd-route, gsd-codes, gsd-guest, gsd-sdk, gsd-python, gsd-redact, gsd-sched-core, gsd-envelope, gsd-taskwriter`), matching the orchestrator-supplied `cargo metadata` measurement. `exclude = ["crates/gsd-ipc", "crates/gsd-cli"]` with reasons in the comment at `Cargo.toml:27-28` (ipc unused/incomplete; cli has an invalid manifest — visibly duplicated dependency keys in `crates/gsd-cli/Cargo.toml`). `crates/` on disk has 25 directories: the 22 members + the 2 excluded + `crates/concurrency/`, which appears in neither `members` nor `exclude`; its membership intent is unknown (§4). “22 crates” is correct only in the workspace-member sense. |
| C9 | OTel 0.33 + Prometheus | corrected | `Cargo.toml:44-50`: `tracing 0.1`, `tracing-subscriber 0.3`, `metrics 0.23`, `metrics-exporter-prometheus 0.13`, and `opentelemetry / opentelemetry-sdk / opentelemetry-otlp` all at **0.33**. But `crates/gsd-observability/Cargo.toml:13-19` depends on the three OTel crates (used in `src/lib.rs:25-28`) and does **not** directly depend on `metrics` or `metrics-exporter-prometheus`; no crate in `crates/` references the Prometheus exporter (grep of `crates/**/*.toml,rs`). Corrected claim: OTel 0.33 is wired in gsd-observability; the Prometheus exporter is a workspace-level available dependency whose direct consumption is unknown (§4). |
| C10 | `.swarm` state: ~133 MB `events.jsonl`, unrotated; `live.json` snapshot | verified (size/count) / unknown (rotation elsewhere, freshness) | `.swarm/events.jsonl` measures 132.7 MB and 304,210 lines; `.swarm/` totals ~156 MB. No rotation/truncation logic was found in `swarm/runlog.py`, `swarm/telemetry.py` or `swarm/paths.py` — telemetry only tail-reads (`swarm/telemetry.py:57,898-909`, 256 KB tail window). External rotation (logrotate/systemd) is outside target reads → §4. `.swarm/live.json:1`: schema `swarm.live.v1`, `correlation_id be3738f5-…`, `seq 910`, swarm state `running` with `waiting 11, completed 5, running 0`. It is a snapshot at read time; whether it describes a currently live run is unknown (§4) and this doc treats it as stale-until-proven. |
| C11 | `workpool` is a runtime component | corrected: **prose-only** | In code search across `omp/src`, `swarm/`, `scripts/`, the token `workpool`/`work pool` occurs only in prose: A01 prompt/skill text generated by `scripts/_write_skills.py:227-234` and `scripts/build_agents.py` (“inside a workpool child”, “do not skip creating the work pool”), a comment at `omp/src/guard.ts:157`, and a test string `workpool('scout')` in `omp/test/guard.test.ts:171`. No tool, registry entry, module, or type named workpool exists in the target reads. Any brief text implying a workpool subsystem/API is corrected to: workpool is vocabulary in orchestrator prose for a pool of dispatched `task` children, nothing more. |
| C12 | `orch_plan` surfaces an `IntegrityError` (from `autonomous.log`) | corrected: historical incident, not current behaviour | Present: `.swarm/autonomous.log:1-10` records `plan_rc 2` with `plan_out` = E-INTERNAL `IntegrityError: UNIQUE constraint failed: tasks.task_id` from an `orch_plan` run against repo `/root/src/repos/agent-substrate` (brief `"1"`). Current code contradicts recurrence as a raw leak: `scripts/orch_plan.py:481-482` catches `sqlite3.IntegrityError` and re-raises `SwarmError(E-CONTRACT, “prefix … already in use; pass a new --prefix”)`, and plan re-runs reuse-or-refuse before creating (`orch_plan.py:438-456`). The log is undated in-band and concerns another repo's run; its date/applicability here is unknown (§4). Claim corrected to: an IntegrityError escape *happened once* (recorded), and the current handling converts it to E-CONTRACT. |
| C13 | Substrate leases backstop swarm tasks (LEASE-05..09) | verified as design doc; implementation unknown | `docs/substrate-leases.md:1-22,51-92,170-191`: lease per Graph-of-Thought node, Task Store remains lifecycle authority, claim outcomes table (`held/denied/refused/busy/unleased/off`), keeper at TTL/3, TTL default 900 clamped [30, 86400]. The “Graph lease contract (N4 D2)” extension at `docs/substrate-leases.md:204-239` explicitly reverses fail-open toward fail-closed acquire *behind a flag defaulting to current behaviour*, gated on A01 acknowledgement + migration note + one Nightly+30d warn-data cycle. Code (`swarm/substrate_lease.py` etc.) was not in target reads, so implementation conformance is unknown (§4) — the doc must not be cited as proof the code does this today. |

## 3. NFRs for the follow-on milestone (measurable, from verified truth)

| ID | Kind | Target | Verified by |
|---|---|---|---|
| NFR-42215-P1 | perf | `events.jsonl` growth is bounded by an explicit rotation/retention rule before the post-v2.4 milestone dispatches its first wave; current unbounded size is 132.7 MB (C10). | Re-measure of `.swarm/events.jsonl` at milestone start (A01/A13). |
| NFR-42215-S1 | security | Explicit `GSD_ENGINE=rust` with a signing key present starts the binary only when its sha256 matches `GSD_ENGINE_BIN_SHA256`; otherwise E-POLICY (already specified in `swarm/engine_select.py:11-13,150-166`). No new key handling is introduced by this program. | Existing engine_select tests at implementation time (A10 gate). |
| NFR-42215-R1 | compliance | No unverified claim from §4 is promoted to “verified” in any downstream doc without a new target-read citation. | A02 re-verification at milestone intake. |

## 4. Unknown list (not asserted anywhere; each needs its named evidence)

1. **Brief's original baseline list** — the brief list itself was not a target read; §2 C3 corrects by superseding enumeration from `agents.json`, not by diffing the brief text.
2. **Policy enforcement mechanics** — which validator enforces `capability_policy` 10–15 and how the 21-tool shared baseline is exempted/counted (C1 vs C3).
3. **v2.4 status** — tag, roadmap completion, and the exact cut-line for “after v2.4” (R1); no v2.4 artifact in target reads.
4. **Hard-route 50-line/3-file origin** (R3) and **correlation-draft procedure detail** (R4) — rulings without repo procedure text.
5. **`crates/concurrency/` intent** — member-to-be, vendored, or dead (C8).
6. **Prometheus exporter consumption** — which binary/crate, if any, builds the exporter at runtime (C9).
7. **`events.jsonl` external rotation** and **`live.json` freshness** — logrotate/systemd state and whether correlation `be3738f5-…` is live (C10).
8. **`gsd_engine` binary elsewhere** — `GSD_ENGINE_BIN` env or a binary outside `target/release/` in the deployment environment (C6).
9. **`autonomous.log` IntegrityError date/context** and whether the substrate-repo run shares this codebase version (C12).
10. **Substrate lease implementation conformance** — `swarm/substrate_lease.py`, `scripts/swarm_run.py` lease paths vs `docs/substrate-leases.md` (C13), including whether the fail-closed reversal flag exists in code.
11. **Raw `cargo metadata` output** — used as an orchestrator-supplied measurement, corroborated by the `Cargo.toml` member list (C8) but not re-run here (gates/tests skipped by assignment).

## 5. Return path

1. This doc is the node's only output (plus the task result to A01/Main). No code, no tracker write, no gate run.
2. **Return to:** A01 (orchestrator) / Main for the planning graph `ut-2176909abe`. Downstream nodes consume §2 as corrected facts and §4 as their evidence backlog; §1 rulings are binding on them.
3. **Program start condition:** the program executes as a new milestone **after v2.4** (R1), opened under a drafted correlation (R4), with read-only routes Rust-first where registered (R2) and any change over the **50-line / 3-file** default hard-routing to the full milestone path (R3).
4. **First actions of that milestone (owners, not this node):** re-verify §4 items 2, 6, 7, 10 (A02/A07/A13 as applicable); decide `crates/concurrency/` membership (A03); land an `events.jsonl` rotation rule meeting NFR-42215-P1 before first dispatch (A01/A13).
5. **Blocked/unknown handling:** if any §4 item blocks a downstream node's acceptance criteria, that node returns BLOCKED with the item number from §4 as its `needs`, rather than re-asserting the unverified claim.

## 6. Traceability

| Requirement | Source evidence | Downstream consumer |
|---|---|---|
| US-42215-1 / AC-42215-1 | §2 rows C1–C13 (each cited) | All Wave-2+ program nodes via A01 |
| AC-42215-2 | §4 items 1–11 | Milestone intake re-verification (NFR-42215-R1) |
| AC-42215-3 | §1 R1–R4, §5 | New milestone after v2.4 (A01 planning) |
| NFR-42215-P1/S1/R1 | C10 / C6 / §4 | A13 / A10 / A02 at milestone start |
