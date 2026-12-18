# Wiring map and reachability audit

Every entrypoint traced to the modules it reaches. Orphan or dead paths are flagged here, not deleted.

## Entrypoints

| Entrypoint | Reaches |
|---|---|
| `crates/gsd-server/src/main.rs` | `gsd_server::{router_with_projects_and_swarm, ServerConfig, SwarmConfig, SwarmSurface, projects::{ProjectRegistry, ProjectConfig}}` -> `gsd-pool` (ChatPool), `gsd-failure` (BreakerRegistry), `gsd-proto` |
| `crates/gsd-server/src/lib.rs` | chat routes (`/threads...`), project routes (`/v1/projects/...`), readiness (`/ready`), liveness (`/health`), swarm surface (`/swarm/dispatch`, `/swarm/tasks/:id`, `/swarm/tasks/:id/transition`), admission middleware |
| `crates/gsd-nif/src/lib.rs` (Elixir `SwarmControl.Native`) | `gsd-server::projects::ProjectRegistry` -> `gsd-pool`, `gsd-failure`; Rustler `Elixir.SwarmControl.Native` |
| `crates/gsd-python/src/lib.rs` (`swarm._native`) | `gsd-codes`, `gsd-failure` (retry + `CircuitBreakerRegistry`), `gsd-route`, `gsd-redact`, `gsd-sched-core`, `gsd-pool` (`ChatPool`/`Governor`), `gsd-graph*` routes |
| `scripts/swarm_run.py` | `swarm.taskstore`, `swarm.results`, `swarm.claims`, `swarm.limiter`, `swarm.retry`, `swarm.runtime`/`rust_scheduler` (native loop via `swarm._native.run_scheduler`), `swarm.loop_guard`, `swarm.tool_usage`, `swarm.scheduler_delegate` (new: gsd-server delegation), `swarm.telemetry`, `swarm.gates`, `swarm.verdicts` |
| `elixir/swarm_control` (`SwarmControl.Application`) | `SwarmControl.ProjectRegistry` (Registry), `SwarmControl.ProjectSupervisor` (DynamicSupervisor) -> `SwarmControl.ProjectRuntime`, `SwarmControl.Endpoint` -> `SwarmControl.Router` -> `HealthController`/`ProjectController` -> `SwarmControl.Projects` -> `SwarmControl.Native` (NIF) -> `gsd-server` |
| `omp/src/index.ts` | `commands.ts` (`/swarm`), `hooks.ts` (`before_agent_start`, Phoenix trigger), `guard.ts`, `tools.ts` (swarm_*), `bridge.ts`, `swarm_bar.ts`, `phoenix.ts` (trigger) |
| `scripts/swarm_tool.py call` | `swarm/tool_registry.py` -> `swarm/tool_envelope.py` -> `swarm/tools/aNN_tools.py` |
| `.github/workflows/ci.yml` | jobs: test, rust, clippy, parity-rust, scheduler, browser, supply-chain, elixir (new) |
| `.github/workflows/wheel.yml` | maturin abi3 wheel build, mypy strict, stubtest `swarm._native` |

## Python package (`swarm/`)

| Module | Role |
|---|---|
| `errors.py`, `clock.py`, `atomic_file.py` | shared taxonomy, clocks, atomic writes |
| `taskstore.py`, `results.py`, `claims.py`, `limiter.py`, `retry.py` | scheduling core |
| `rust_scheduler.py`, `engine_select.py`, `engine_defaults.py` | native loop bindings and engine selection |
| `loop_guard.py`, `tool_usage.py`, `tool_envelope.py`, `tool_registry.py` | in-loop re-prompt, tool-use gate, XML envelope, registry tools |
| `gsd_server_client.py`, `circuit_breaker.py`, `scheduler_delegate.py` | HTTP client to `gsd-server`, breaker (native-first), delegation adapter (new) |
| `phoenix_client.py` | HTTP client to the Elixir control plane |
| `hitl_ledger.py` (new) | HITL ledger parse/render/validate/gate/answer |
| `idempotency.py` (new) | file-backed idempotency store, typed missing-key error |
| `bulkhead.py` (new) | per-dependency bulkhead with typed saturation |
| `external_fakes.py` (new) | deterministic offline fakes for Muse, CI, Notion, Linear, Omp |
| `gates.py`, `verdicts.py`, `telemetry.py`, `observability.py`, `handover.py`, `manifest.py`, `tool_registry.py` | gates, telemetry, handover, agent manifest, registry |
| `graph_quality.py`, `graph_compiler.py`, `graph_planner.py`, etc. | graph engineering plane |

Flagged (not deleted): `swarm/loop_guard.py` and `swarm/tool_usage.py` are active only with
`SWARM_TOOL_USAGE_GATE` on; `crates/gsd-ipc` and `crates/gsd-cli` are excluded from the workspace
(declared in root `Cargo.toml` excluded list); `crates/gsd-failure::isolation::FailureIsolation` has
no production callers beyond tests (declared surface).

## Configuration sources

| Variable family | Owner |
|---|---|
| `GSD_SERVER_*`, `GSD_CIRCUIT_*` | `crates/gsd-server/src/main.rs` |
| `SWARM_DIR`, `SWARM_MAX_IN_FLIGHT`, `SWARM_DRAIN_GRACE_S` | `crates/gsd-server/src/swarm_surface.rs` |
| `SWARM_SCHEDULER_DELEGATE`, `SWARM_SCHEDULER_PROJECT` | `swarm/scheduler_delegate.py` + `scripts/swarm_run.py` |
| `SWARM_LOOP_*`, `SWARM_TOOL_USAGE_GATE`, `SWARM_TOOL_OUTPUT_*`, `SWARM_TOOL_OUTPUT_FORMAT` | `scripts/swarm_run.py`, `swarm/tool_usage.py`, `swarm/tool_envelope.py` |
| `GSD_ENGINE`, `SWARM_PURE_PYTHON`, `SWARM_CLAIMS_ENGINE` | `scripts/swarm_run.py`, `swarm/claims.py` |
| `SWARM_PHOENIX_URL`, `SWARM_PHOENIX_TOKEN`, `SWARM_PHOENIX_PORT`, `SWARM_PHOENIX_SECRET_KEY_BASE` | `omp/src/phoenix.ts`, `swarm/phoenix_client.py`, `elixir/swarm_control/config/*.exs` |
| `SWARM_CIRCUIT_FAILURE_THRESHOLD`, `SWARM_CIRCUIT_COOLDOWN_MS` | `swarm/circuit_breaker.py` (`from_env`) |
| `SWARM_RETRY_*`, `SWARM_RATE_COOLDOWN_S`, `SWARM_HEARTBEAT_S`, `SWARM_STALL_AFTER_S`, `SWARM_CANCEL_GRACE_S`, `SWARM_SHUTDOWN_BUDGET_S`, `SWARM_FAIL_STREAK`, `SWARM_HANDOVER_*`, `SWARM_BAR_*` | see `docs/swarm-command-center.md` env table |
| `SWARM_*` swarm-surface tuning (`SWARM_SERVER_*` in `SwarmConfig::from_env`) | `crates/gsd-server/src/swarm_surface.rs` |

## v2.8 wiring additions (2026-12-17)

| Unit | Entrypoint | Notes |
|---|---|---|
| `gsd-pool` public `Executor` + `ChatPool::with_executor` | `crates/gsd-pool/src/chat.rs`, `crates/gsd-pool/tests/failure_injection.rs` | custom executors for failure-injection harness; `CancelToken::is_cancelled` public |
| `gsd-failure::panic_guard::catch_nif` | `crates/gsd-failure/src/panic_guard.rs`, `tests/panic_guard.rs` | panic -> `E-INTERNAL: panic in native call: ...`; used by every NIF |
| `gsd-nif` version/project_summary + catch_nif | `crates/gsd-nif/src/lib.rs` | `version/0` (`swarm.nif.v1`), `project_summary/1`; every NIF wrapped in `catch_nif` |
| `soak_two_projects` binary | `crates/gsd-server/src/bin/soak_two_projects.rs`, `tests/soak_two_projects.rs` | two-project isolation/restart/breaker-store/memory evidence; `docs/rust-server.md` |
| HITL dispatch gate + queue | `swarm/hitl_gate.py`, `swarm/hitl_queue.py` | `DispatchBlocked` E-POLICY `BLOCKED_ON_HITL`; durable parked steps; `docs/runbooks.md` RB-HITL |
| Merge gate + lease | `swarm/merge_gate.py`, `swarm/merge_lease.py` | fail-closed evaluation, fencing tokens, post-merge revert; `docs/merge-gate.md` |
| Phase content + tracker sync | `swarm/phase_content.py`, `swarm/tracker_sync.py` | provenance extraction; conflict state machine; fixture-only writes; `docs/runbooks.md` RB-TRACKER-SYNC |
| Capability manifest | `swarm/capability_manifest.py`, `scripts/_write_capability_manifest.py` | publishes `docs/capability-manifest.json` and `omp/capability-manifest.json` byte-identically; `--check` |
| Phoenix boot + routes | `elixir/swarm_control/lib/swarm_control/boot.ex`, `router.ex`, `controllers/project_controller.ex` | `GET /api/version`, `GET /api/hitl/queue`, `GET /api/projects/:project/workpool`; boot validation in `application.ex`; `docs/phoenix-control-plane.md` |
| Omp trigger idempotency | `omp/src/phoenix.ts` | optional `jobId` -> deterministic `msg_id` (`omp-<sha256 prefix>`), payload `job_id` |
| Degradation suite | `tests/test_degradation_control.py`, `elixir/swarm_control/test/degradation_test.exs` | RB-* invariants offline; `docs/degradation-matrix.md` |

## v2.9 additions (2026-12-17)

| Unit | Entrypoint | Notes |
|---|---|---|
| `gsd-nif-core` pure leaf | `crates/gsd-nif-core/src/lib.rs`, `crates/gsd-nif-core/tests/primitives.rs` | `tagged` catch_unwind, `version_payload`, `validate_project_name`, `check_id`, `check_payload_len`, `parse_bounded_json`; no PyO3/tokio |
| `gsd-nif` classification + caps | `crates/gsd-nif/src/lib.rs` | `version/0` normal; DirtyIo queue ops; DirtyCpu registry/mutating; wires leaf caps |
| NIF purity audit | `scripts/verify_nif_purity.py`, `tests/test_nif_purity.py` | leaf deps, panic profiles, cargo tree, classifier attrs, ldd/nm zero libpython |
| Isolation core | `crates/gsd-server/src/scope.rs`, `crates/gsd-server/tests/isolation.rs` | `ProjectId` (no Default), admission-minted `ProjectScope`, CrossProject/ScopeEscape errors, symlink-escape rejection |
| Breaker policy core | `crates/gsd-failure/src/breaker_policy.rs`, `tests/breaker_policy.rs` | validated config listing offending keys, failure classifier, `record_classified` |
| Degradation suite (Rust) | `crates/gsd-failure/tests/degradation.rs` | RB-BREAKER-DURABILITY, RB-OPEN-CIRCUIT, RB-ISOLATION, RB-BULKHEAD |
| Dependency guards | `swarm/dependency_guards.py`, `tests/test_dependency_guards.py` | 7 dependencies (omp/linear/notion/muse/python_bridge/nif_edge/http_edge), per-project-per-dependency breaker+bulkhead, global backstop, typed CircuitOpen/BulkheadSaturated |
| Decomposition bounds + fairness | `swarm/decompose_bounds.py`, `swarm/project_fairness.py`, `tests/test_decompose_bounds.py`, `tests/test_project_fairness.py` | validated limits listing offending keys, typed self-decomposition/bound refusal, round-robin cross-project queue |
| Child idempotency keys | `swarm/idempotency.py` (`derive_child_key`) | parent key + phase-step + subtask index (attempt excluded) |
| omp correlation + fixtures + drift | `omp/src/phoenix.ts`, `omp/src/capabilities.ts`, `omp/src/index.ts`, `tests/fixtures/omp/trigger_cases.json`, `omp/test/{phoenix,capabilities,omp_fixtures}.test.ts` | result `correlation`; byte-identical manifest drift check fails startup; recorded fixtures replay with non-loopback fetch denied |
| Tracker HTTP transports | `swarm/tracker_transports.py`, `tests/fixtures/{notion,linear}/`, `tests/test_tracker_transports.py` | loopback fixture-only Notion/Linear transports, token redaction, upsert/conflict/429/zero-duplicate, provenance mapping; `TrackerSync` fixture_only hook |
| Config registry + preflight | `swarm/config_registry.py`, `scripts/config_check.py`, `tests/test_config_registry.py` | single validated env table, offending keys listed, boot preflight exit 2 |
| Tool audit + capability scope catalog | `swarm/tool_audit.py`, `swarm/capability_scopes.py`, `scripts/_write_capability_scopes.py`, `docs/capability-scopes.json`, `tests/test_tool_audit.py`, `tests/test_capability_scopes.py` | invocation audit (correlation/project/worker/tool/duration/outcome, redacted payloads), `resolve_tool` fail-fast, `required_scopes`/`limits` in manifest |
| Reachability audit | `scripts/reachability_audit.py`, `tests/test_reachability_audit.py` | reachable modules vs flagged orphans (never deleted); report in `.planning/phases/PH-20-audit-closeout/` |

