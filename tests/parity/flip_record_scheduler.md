# Flip record: native scheduler (phase 14.4)

**Status: NOT FLIPPED. Python is the default. Every criterion below is pending.** This file is the record template. It asserts no flip, no speed-up, and no passed S6 or S7. Fill a row only from its evidence file, and leave it pending until that file exists.

## State

| Item | State |
|---|---|
| Default engine | `python`. The Python `Scheduler` runs every swarm run unless `GSD_ENGINE=rust` is set. The selector is `scheduler_engine()` in `scripts/swarm_run.py`; the default constant is `SCHEDULER_DEFAULT_ENGINE` (`python`) |
| Native runtime | `run_scheduler` in `swarm._native` (crates `gsd-sched-core` and `gsd-python`). Opt-in through `GSD_ENGINE=rust`; the selector is wired |
| Switch | `GSD_ENGINE`: `python` (default, oracle) or `rust` (native). The scheduler does not read `GSD_ENGINE_BIN` |
| Rollback | One switch: `GSD_ENGINE=python`. `SWARM_PURE_PYTHON=1` also forces Python and wins over `GSD_ENGINE` |
| Architecture | B. Rust owns the worker pool threads and the decision loop. Python keeps session execution, the Task Store, telemetry, leases, handoffs, signals and signing, reached through sixteen callbacks |
| Speed-up | None claimed. The flip needs a qualifying quiet-host S6 with paired p50 and p95 both strictly below 1.00 |
| Explicit approval | None recorded |

## Approved limits

| Limit | Answer | Rule |
|---|---|---|
| CI route | "Scoped feature-push CI" | Push trigger only after local S5 is green; only the literal branch `feat/v2.4-rust-wasm-core` is pushed, by A01/Main; main and PR triggers kept; no PR, protected push, merge or CI waiver |
| Shutdown | "Cooperative callback bound" | The budget starts at the Python-observed `CancelRequest`, not at kernel delivery. Blocked Python callbacks are not force-preempted. Callback and GIL delay count against the budget |
| Panic | "Scoped native panic guard" | The process hook applies only to marked native scheduler work; other panics reach the prior hook. A panic in marked work fails that task with `E-INTERNAL`. No debug API, no new dependency |
| Priority | Plan rule (D-P47) | Unknown or missing priority is P2 |
| Keys | Plan rule (A10) | Keys never enter Rust |

## Criteria

Numbering follows `.planning/phases/14.4-rust-scheduler-runtime-and-default-flip/14.4-CONTEXT.md`. Every status is pending. The tree-state column records what exists in the working tree; it is not evidence.

| # | Criterion | Evidence to attach | Tree state (not evidence) | Status |
|---|---|---|---|---|
| 1 | Core crate: `gsd-sched-core` builds; `cargo fmt --check` and clippy with `-D warnings` clean for `gsd-sched-core`, `gsd-scheduler` and `gsd-python` | fmt and clippy output with exit codes | | pending |
| 2 | Vector parity: every committed and seeded vector equals the Python oracle through the real extension, 0 skipped | `tests/parity/test_scheduler_parity.py` output | file present | pending |
| 3 | Binding: `swarm._native` exports the names with `.pyi` stubs; strict mypy; stubtest passes or the gap is recorded; GIL released | `tests/parity/test_scheduler_binding.py`, mypy and stubtest output | test file present, untracked | pending |
| 4 | Selector, off by default: unset or `python` runs Python; `rust` runs native; any other value is refused with `E-INPUT` before dispatch; `SWARM_PURE_PYTHON=1` wins; an explicit `rust` whose extension lacks `run_scheduler` is refused with `E-DEP` before any claim, with no warning and no fallback; both engines log `scheduler_engine: <name>` | selector tests for `run()` (S3.2) | `scripts/swarm_run.py` `scheduler_engine()` (lines 1538-1550) and `_native_scheduler()` (lines 1553-1564) implement the selector; `tests/test_scheduler_engine_rig.py` lines 153-229 test `run()` selection. Not evidence | pending |
| 5 | Black-box parity: `tests/test_scheduler_continuous.py` under `SWARM_TEST_ENGINE=python` and `=rust`, 0 failures and 0 skips; the Rust leg proves native entry, not fallback; the 15 of 49 cases that do not exercise the native scheduler by selector are mapped in `14.4-INPROCESS.md` | both-leg run output, native-entry marker assertion, the mapping | rig selector present; no native leg yet | pending |
| 6 | Ports parity: telemetry, leases, handoffs, reconcile reruns, `--once`, `--max-rounds`, rounds mode, the internal-failure limit and `extension_down` give the same records on both engines, modulo timestamps and ids | `tests/test_scheduler_ports.py` output | `tests/test_scheduler_ports.py` present; contents not reviewed; no output recorded | pending |
| 7 | Cancel and signals: timeout, SIGINT, SIGTERM and force; exit status 128+signum; no orphan process; no flag left; budget respected under the cooperative bound; a stuck worker does not keep the process alive | cancel tests on the Rust leg; S5.4 stuck-worker, delayed-loop/GIL and idle-final-drain handshakes | `tests/parity/test_scheduler_threads.py` present; contents not reviewed; no cancel run recorded | pending |
| 8 | Robustness: a worker panic or Python exception fails only its task (`E-INTERNAL`); a loop-thread exception keeps its type and exit mapping; 8 to 32 workers under stress, no deadlock; no Rust lock held across a Python call | `tests/parity/test_scheduler_threads.py`; Rust fake-port tests | `tests/parity/test_scheduler_threads.py` present; contents not reviewed; no run recorded | pending |
| 9 | Measured performance, no speed claim: paired Python/Rust pass latency (fake ports, 50 and 500 ready tasks; 12-task fixture) and quiet-host A2, host load recorded; both paired p50 and p95 strictly below 1.00 | S5.2 output; A2 paired records in `tests/perf/baseline.md` (new 14.4 section) and `.planning/a2-quiet-run/` | existing A2 runs are moderate-load (mean load 11.04 in the recorded run) and Python-only; they do not count | pending |
| 10 | Flip evidence (S7 only): quiet-host A2 with both legs; this record complete; user approval recorded in `.planning/STATE.md`; default changed in one place; after the flip `GSD_ENGINE=python` runs the black-box suite green and `SWARM_PURE_PYTHON=1` forces Python | S6 section, this file, STATE entry, post-flip run output | nothing recorded | pending |
| 11 | Existing gates: ruff, strict mypy, registries, `_check_pins.py` unchanged, full pytest, `bun test tests/ts`, `cd omp && bun run test`, parity harness on both legs, `cargo test --workspace --locked` | gate outputs with exit codes | not run for this record | pending |
| 12 | Docs: runbook section "Select the scheduler engine"; AGENTS.md names the `_native` scheduler functions; the limits are stated | runbook and AGENTS.md text, link check | text written; not verified | pending |

## Pipeline steps

| Step | Unit | Evidence | Status |
|---|---|---|---|
| S5.1 | Parity run: both legs of the black-box suite, harness and full gate list; triage and fix | `tests/parity/records/14.4/scheduler-s5.md` | pending |
| S5.2 | Bench: pass latency with fake ports (50 and 500 ready tasks) and the 12-task fake-omp fixture; paired `GSD_ENGINE` leg; `/proc/loadavg` at start and end | `tests/perf/scheduler_engines.py` and `tests/perf/run.sh` outputs in `scheduler-s5.md`. The existing `tests/perf/records/14.4/scheduler-engines-results.txt` is the historical D-P26 benchmark, not S5.2 | pending |
| S5.3 | Docs: runbook section, AGENTS.md, this record | files named in this record | pending |
| S5.4 | Native thread, GIL, stuck-worker, idle-drain and panic tests | `tests/parity/test_scheduler_threads.py` (present; contents not reviewed; no S5.4 result recorded) | pending |
| Local S5 | The parent records local S5 green | `tests/parity/records/14.4/scheduler-s5.md` | pending |
| CI base | `scripts/ci_scheduler_rust.sh`, `.github/workflows/ci.yml`, `tests/test_scheduler_ci.py`; no feature push trigger yet | files and CI run | pending |
| CI feature push | Trigger for `feat/v2.4-rust-wasm-core` only after local S5 green; actual Omega exact-head result and artifacts | `scheduler-s5.md` | pending |
| S6 | Quiet-host paired A2: path (a) and the 12-task fixture, 3 warm-ups and 50 samples per leg, load before, during and after; verdict against criterion 9 | `tests/perf/baseline.md` (new 14.4 section), `.planning/a2-quiet-run/` | pending; blocked on a quiet window (1-minute load below 1.5 for ten minutes) |
| S7 | Flip: change the one default constant; update selector tests, runbook and this record; verify rollback | this record, STATE entry, post-flip runs | pending; blocked on the S6 verdict and explicit user approval |

## Evidence files still to be produced

| File | Holds | State |
|---|---|---|
| `tests/parity/records/14.4/scheduler-s5.md` | S5 closure: parity, both legs, S5.2 bench output, S5.4 results, exact-head Omega result | not present |
| `tests/perf/baseline.md`, new 14.4 section | Paired quiet-host A2 verdict against criterion 9 | not present; the file holds only the 2026-10-25 moderate-load sections |
| `.planning/a2-quiet-run/` paired outputs | Alternating `GSD_ENGINE=python` and `rust` legs with hardware fingerprint and load before, during and after | not produced; the existing `quiet-run.txt` and `load-during.txt` are Python-only and moderate-load |
| `.planning/STATE.md` approval entry | The user's explicit flip approval, recorded by the orchestrator | not recorded |
| Rollback proof | Black-box suite under `GSD_ENGINE=python`; `SWARM_PURE_PYTHON=1` run after the flip | not run (S7) |

## Approval and sign-off

| Item | State |
|---|---|
| Explicit user approval to flip | none |
| Quiet-host window | not reached |
| Flip decision | not made; `python` remains the default |
| Speed-up claim | none (criterion 9 rule) |

## Completing this record

- Attach, for each row, the command, its exit code, the artifact path and its SHA-256.
- Do not mark a row passed from a contended run, a fake-port result or a historical benchmark.
- Keep a row pending until its evidence file exists. A row that fails its criterion is recorded as failed, with the reason.

## Evidence fields (not recorded)

| Field | State |
|---|---|
| Source digest (sha256 of the tree that was built) | not recorded |
| `gsd_engine` binary digest (`GSD_ENGINE_BIN_SHA256`) | not recorded |
| `swarm._native` extension digest | not recorded |
| Suite digest (`tests/test_scheduler_continuous.py` against `SCHEDULER_CONTINUOUS_SHA256`) | not recorded |
| Commands and exit codes | not recorded |
| JUnit reports (the `junit-*.xml` files written by `scripts/ci_scheduler_rust.sh`) | not recorded |
| Witness files (`SWARM_SCHEDULER_WITNESS`, for example `witness-python.txt`) | not recorded |
| No-gain decision | not recorded |
| Quiet-host qualification (1-minute load below 1.5 for ten minutes) | not reached |

## Evidence inventory — 2026-12-11 (appended; no status changed)

Existence and pointer check only, performed 2026-12-11. No tests, builds or gates were run for this appendix, and no run output is claimed from file existence alone. Every criterion row 1–12 above keeps its existing `pending` status; this section flips nothing and claims no pass, no speed-up and no S6 or S7 completion. A pointer below means the named file or recorded historical statement exists; `MISSING` means the evidence the criterion asks to attach is not present in the tree checked.

### Default engine and S5/S6/S7 state

| Item | State on 2026-12-11 |
|---|---|
| Default engine | Still `python`. `scripts/swarm_run.py:2397` reads `SCHEDULER_DEFAULT_ENGINE = "python"`; the selector is `scheduler_engine()` at `scripts/swarm_run.py:2444`, with `_native_scheduler()` immediately after it. The inline comment at line 2397 states only the separately approved S7 change flips it to `rust`. |
| S5 | Pending, not green. `tests/parity/records/14.4/` does not exist (only `14.3/` and `14.5/` are present under `tests/parity/records/`), so `tests/parity/records/14.4/scheduler-s5.md` is MISSING and the pipeline rows for S5.1, S5.2, S5.4 and Local S5 above remain pending. |
| S6 | Pending, blocked on a qualifying quiet window. `tests/perf/baseline.md:3` records only the two 2026-10-25 moderate-load runs and states neither is a quiet-host baseline; `tests/perf/baseline.md:65` records the later run as contended (mean load 11.04, at or above 4.0 for 39 of 41 readings). No new 14.4 section exists in that file, and `.planning/a2-quiet-run/` holds only that Python-only moderate-load material (`quiet-run.txt`, `load-during.txt`). |
| S7 | Pending, blocked on the S6 verdict and explicit user approval. No flip approval is recorded in `.planning/STATE.md`; the D-P47 entries there state that an explicit default-flip approval is still required and that S7 needs separate explicit approval and exercised rollback. **A user ruling is still required before any flip: the default stays `python` until that ruling is recorded.** |

### Per-criterion evidence pointers (rows 1–12)

| # | Existing evidence pointer | Missing |
|---|---|---|
| 1 | Historical pointer only: `.planning/milestones/v2.4-phases/14.4-rust-scheduler-runtime-and-default-flip/14.4-VERIFICATION.md:64` records fmt and clippy clean and `cargo test` 213 passed on `81cb52a` (2026-10-29); `crates/gsd-sched-core` exists in the tree. | MISSING: current-tree fmt and clippy output with exit codes attached to this record. |
| 2 | `tests/parity/test_scheduler_parity.py` exists; historical pointer at `14.4-VERIFICATION.md:65` (237 tests, 0 skipped, JUnit read 2026-10-29, extension built by `maturin develop`). | MISSING: current run output with exit codes and skip count attached to this record. |
| 3 | `tests/parity/test_scheduler_binding.py` exists (its docstring at line 1 names the frozen 14.4 scheduler boundary) and `swarm/_native.pyi` exists; historical S1.4-only pointer at `14.4-VERIFICATION.md:66`, which also records that the S3.1 names were never built at that checkpoint. | MISSING: current strict-mypy and stubtest output (or a recorded stubtest gap) attached to this record. |
| 4 | Selector implementation pointer: `scripts/swarm_run.py:2397` (default constant), `scripts/swarm_run.py:2444` (`scheduler_engine()`, including the `E-INPUT` refusal and `SWARM_PURE_PYTHON=1` precedence) and `_native_scheduler()` after it (the `E-DEP` refusal before any claim); selector test file `tests/test_scheduler_engine_rig.py` exists, cited at line 36 above. | MISSING: recorded selector-test run output with exit codes attached to this record; the code and test-file pointers are not run evidence. |
| 5 | `tests/test_scheduler_continuous.py` exists; the 15-of-49 mapping file `14.4-INPROCESS.md` exists in the 14.4 phase directory; historical pointer at `14.4-VERIFICATION.md:68` records only the Python leg at the D-P26 checkpoint. | MISSING: both-leg (`python` and `rust`) run output with 0 failures and 0 skips, the native-entry marker assertion, and `tests/parity/records/14.4/scheduler-s5.md`. |
| 6 | `tests/test_scheduler_ports.py` now exists (25.4K in the tree; its docstring at line 1 describes the real native binding driven through `swarm.rust_scheduler` with fake ports). This supersedes the historical note at `14.4-VERIFICATION.md:69` that the file was never written. | MISSING: recorded run output for this file on both engines; no ports-parity result is attached to this record. |
| 7 | `tests/parity/test_scheduler_threads.py` exists (14.4K in the tree; its docstring at line 1 describes the native loop thread driven through `swarm.rust_scheduler.RustScheduler`). | MISSING: recorded cancel and signal runs on the Rust leg (timeout, SIGINT, SIGTERM, force; exit 128+signum; no orphan; no flag left) and the S5.4 stuck-worker, delayed-loop/GIL and idle-final-drain handshake results. |
| 8 | `tests/parity/test_scheduler_threads.py` exists as above; historical pointer at `14.4-VERIFICATION.md:71` records the core pool, selection and decision-loop thread tests inside the 213 passing crate tests at the D-P26 checkpoint. | MISSING: recorded current run of the threads file and the Rust fake-port robustness results (worker panic and Python exception failing only their task with `E-INTERNAL`; 8 to 32 workers under stress; no Rust lock held across a Python call). |
| 9 | Historical benchmark material exists: `tests/perf/scheduler_engines.py`, `tests/perf/run.sh` and `tests/perf/records/14.4/scheduler-engines-results.txt` (the D-P26 benchmark, host load 23 to 61, per `14.4-VERIFICATION.md:72`); `tests/perf/baseline.md:54-55` records the moderate-load A2 figures and mean load 11.04. | MISSING: paired Python/Rust pass-latency output for this flip (50 and 500 ready tasks; 12-task fixture) with host load recorded, a new 14.4 section in `tests/perf/baseline.md`, paired quiet-host A2 records in `.planning/a2-quiet-run/`, and any paired p50/p95 verdict strictly below 1.00. No speed-up is claimed. |
| 10 | MISSING | MISSING: quiet-host paired A2 (S6), a STATE.md entry recording explicit user flip approval, the one-place default change, and post-flip `GSD_ENGINE=python` and `SWARM_PURE_PYTHON=1` runs. The default constant is unchanged at `scripts/swarm_run.py:2397`. |
| 11 | Historical partial pointers only, at `14.4-VERIFICATION.md:74`: pieces run at the D-P26 checkpoint (strict mypy, stubtest, clippy for the three crates, ruff on touched files), explicitly deferred to Phase 15 for the full list. | MISSING: current gate outputs with exit codes for this record (ruff, strict mypy, registries, `_check_pins.py`, full pytest, `bun test tests/ts`, `cd omp && bun run test`, parity harness on both legs, `cargo test --workspace --locked`). |
| 12 | `docs/operations-runbook.md:290` holds the section `## Select the scheduler engine`; `AGENTS.md:35` names `swarm._native.run_scheduler` and the `GSD_ENGINE=rust` opt-in; `AGENTS.md:341` lists the native exports including `run_scheduler`. | MISSING: a recorded link-check result for this record; the texts above are pointers, not verified evidence. |

### Closing statement

- No criterion row above changed status in this appendix; rows 1–12 remain `pending`.
- S5 is not recorded green, S6 has no qualifying quiet-host verdict, and S7 has not happened.
- The default engine is still `python` (`scripts/swarm_run.py:2397`, `SCHEDULER_DEFAULT_ENGINE`).
- **The user ruling on flipping the default is still required.** Until it is recorded in `.planning/STATE.md` after a qualifying S6, this record stays NOT FLIPPED.

## User ruling 2026-12-11 (HITL)

- Ruling: accept Python-default as `pass_with_recorded_debt` — Phase 14.4 closes with S5/S6/S7 flip evidence owed; no default flip claimed or made. Default remains python (`scripts/swarm_run.py:2397`).
- This appendix and rows 1-12 statuses are unchanged by the ruling; evidence owed remains as inventoried above.
