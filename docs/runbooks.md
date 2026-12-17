# Runbooks, alerts and capacity

Operational runbooks for the Swarm control plane (Rust `gsd-server`, Elixir/Phoenix
`swarm_control`, Python scheduler `scripts/swarm_run.py`). Each `RB-*` id names the symptom,
the signal to check, the first response and the verification that closes the incident.

## Metrics and alerts

| Signal | Source | Warning | Critical / alert |
|---|---|---|---|
| Open circuit breakers | `GET /ready` (`open_circuits`), `GET /v1/projects/:project/circuit` | any project open > 5 min | any open breaker while request rate is normal (page) |
| Breaker state per dependency | `BulkheadRegistry::snapshot` / `GET /v1/projects` | `rejected` rising > 10/min | `state == open` for a dependency shared by several projects |
| Queue saturation | `GET /v1/metrics` (`in_flight == max_in_flight`), `429` ratio | sustained `rejected` > 0 for 60 s | 429 ratio > 25% for 5 min |
| Worker occupancy | Phoenix project runtime `GET /api/project-runtimes`, `gsd-server` worker count | occupancy > 80% for 10 min | no worker progress while tasks are ready (stall) |
| HITL backlog | `open_blocking_ids` / `.planning/HITL_DECISIONS.json` `Open blocking` | any blocking item OPEN > 24 h | phase gate refusing merges for > 1 day |
| CI failures | CI run conclusion / check runs | 1 failed run | 3 consecutive failures on the same branch |
| Delegation refusal | `scheduler.delegate.refused` telemetry event | isolated capacity refusals | repeated skip reasons or start-up `E-DEP` |
| Merge gate blocked | `evaluate_merge_gate(...).allowed == false`; prepare_merge E-POLICY | > 0 for >15 min on an open PR | Inspect decision reasons; never bypass |
| Tracker pending/conflict | `SyncReport.counts["pending"]`, `counts["conflict"]` | pending > 0 with circuit open >5m; conflict > 0 | RB-TRACKER-SYNC |
| NIF panic containment | `E-INTERNAL: panic in native call` errors; `/api/version` handshake | any occurrence | RB-NIF-PANIC |
| Soak failure | `soak_two_projects` exit 1 / `ok:false` | any scheduled soak failure | RB-SOAK-RESTART |

All alerts are evaluated against loopback endpoints; no alert path performs side effects.

## RB-NIF-CRASH

**Symptoms:** BEAM restarts or exits; Phoenix `/health` unreachable. **Describe:** check `dmesg`/journal for
`nif` errors, inspect `erl_crash.dump`. A Rust panic in a NIF must never abort the VM: every NIF entry wraps
`catch_unwind` and returns a tagged error; `panic = "abort"` is forbidden on NIF-reachable crates.
**First response:** stop the Phoenix node (`systemctl stop swarm-control`); the Rust server (if running) keeps
serving chat routes on its own. **Recovery:** restart Phoenix; verify `GET /api/projects` returns 200 and the
Elixir `mix test` NIF test passes. **Verification:** no new `erl_crash.dump`, `GET /health` 200, circuit states
persisted/restored.

## RB-SCHEDULER

**Symptoms:** no new dispatches; tasks stay `PLANNED`/`READY`. **Describe:** check `swarm_run.py` process,
`.swarm/live.json` heartbeat, `SWARM_SCHEDULER` mode. **First response:** inspect last telemetry tick
(`scheduler_tick`); if the runner is wedged, send SIGTERM (cooperative cancel, grace `SWARM_CANCEL_GRACE_S`).
**Recovery:** rerun `swarm_run.py` (recover_stranded marks stale `IN_PROGRESS` rows FAILED for retry).
**Verification:** new `scheduler_tick` events and task state advances.

## RB-PY-BRIDGE

**Symptoms:** Python tool calls fail with import/bridge errors while native scheduler works. **Describe:**
`python3 -c "import swarm._native"` and `GSD_ENGINE=rust`; check `SWARM_PURE_PYTHON`. **First response:** set
`GSD_ENGINE=python` (or `SWARM_PURE_PYTHON=1`) to degrade to the Python oracle; the engine fails closed to
python only when explicitly requested. **Recovery:** rebuild the extension (`pip install -e .`/`maturin
develop`) and re-run `scripts/check_engine_binary.py`. **Verification:** `python3 scripts/check_engine_binary.py`
exits 0 and the scheduler engine witness shows `rust`.

## RB-IDEMPOTENCY

**Symptoms:** duplicate side effects or `E-INPUT: idempotency key is required`. **Describe:** check the
`IdempotencyStore` JSON file for the key; a missing key on a side-effecting call is the caller's bug (typed
`E-INPUT`). **First response:** never delete the store file; a corrupt file raises `E-INTERNAL` at open.
Restore the last good copy (atomic write leaves either old or new complete file). **Recovery:** for `failed`
records, retry with a new key after fixing the cause; `done` records must not be re-executed.
**Verification:** `reserve` returns `existing` for the key and no duplicate side effect is recorded.

## RB-BREAKER-DURABILITY

**Symptoms:** breaker state lost or stale after restart. **Describe:** check the durable store file
(`BreakerStore` JSON) and `merge_records` semantics: newest `(updated_at_unix_ms, seq)` wins; a stale trip never
overwrites a newer close. **First response:** do not hand-edit the file; restore from backup or accept the
recorded state. **Recovery:** rebuild with `BreakerRegistry::from_records`; corrupted JSON fails closed with
`InvalidData` (do not reset silently). **Verification:** `cargo test -p gsd-failure --test circuit_store` and a
restart preserves open state and cooldowns.

## RB-OPEN-CIRCUIT

**Symptoms:** `503 {"error":"circuit breaker open ...","retry_after_ms":N}` or `E-CIRCUIT` in Elixir; `/ready`
reports `degraded: true` and open projects. **Describe:** `GET /v1/projects/:project/circuit`; inspect upstream
dependency health. **First response:** let the cooldown elapse and a single half-open trial run; do not raise
thresholds blindly. After fixing the dependency, `POST /v1/projects/:project/circuit/reset` closes the breaker.
**Recovery:** verify `snapshot.state == "closed"` and `/ready` returns 200. **Verification:** one successful
trial request, then normal throughput.

## RB-ISOLATION

**Symptoms:** suspected cross-project leakage (task/ticket visible in another project). **Describe:** each
project owns its `ChatPool`, breaker, tickets and Phoenix runtime subtree; names are validated
(`[A-Za-z0-9._-]{1,64}`, no `.`/`..`). **First response:** stop the affected project runtime
(`POST /api/projects/:project/stop`) without touching other projects. **Recovery:** reopen a fresh project id;
old threads are scoped to their project. **Verification:** `cargo test -p gsd-server --test projects` and the
Phoenix isolation test pass; same thread id in two projects returns independent payloads.

## RB-HITL

**Symptoms:** phase gate refuses work: `E-POLICY: phase PH-n is blocked by open HITL items: ...`. **Describe:**
`.planning/HITL_DECISIONS.md` / `.json`; `open_blocking_ids(ledger, phase)`. Blocking items never resolve on
timeout. **First response:** surface the open items to a human on the configured channel
(`.planning/HITL_DECISIONS.md` items carry question/why/options/default). **Recovery:** record the answer with
`answer(ledger, id, text)` and re-run `validate(ledger)` (must return `[]`). **Verification:** `gate(ledger,
phase)` returns and the phase gate row shows `Open blocking 0`.

## RB-OMP-NOCONTROLPLANE

**Symptoms:** omp session steers normally but Phoenix sees no project/triggers. **Describe:** `SWARM_PHOENIX_URL`
unset/invalid (non-loopback refused) or Phoenix down; `triggerPhoenix` is fire-and-forget and fail-open, so the
hook never changes its result. **First response:** start `elixir/swarm_control` (or leave it off); check
`GET /health` on port 4041 and `SWARM_PHOENIX_TOKEN`. **Recovery:** no action needed in omp; the run continues.
**Verification:** `omp/test/phoenix.test.ts` green and a `POST /api/projects/:project/threads` appears in
Phoenix logs after a new `/swarm` run.

## RB-GSD-SERVER-DOWN

**Symptoms:** scheduler start fails with `E-DEP: gsd-server unreachable` when `SWARM_SCHEDULER_DELEGATE=gsd-server`;
clients raise `E-DEP`. **Describe:** `curl http://127.0.0.1:7878/health` (bearer not needed) and `/ready`.
**First response:** unset `SWARM_SCHEDULER_DELEGATE` (off) to run the scheduler without delegation, or start
`gsd-server` (`GSD_SERVER_TOKEN=... cargo run -p gsd-server`). **Recovery:** delegation is fail-closed at start
and skips tasks on transient capacity refusals (`delegate:E-CAPACITY`). **Verification:** `/health` shows
`swarm.dispatch == "accepting"` and `/ready` 200.

## RB-PHOENIX-DOWN

**Symptoms:** `PhoenixClient` calls raise `E-DEP`; omp trigger silently skips. **Describe:** port 4041 closed
or token mismatch (401). **First response:** Rust `gsd-server` and Python scheduler are independent and keep
running; restart Phoenix (`mix phx.server` / release) with `SWARM_PHOENIX_SECRET_KEY_BASE` set. **Recovery:**
the NIF registry is in-process; create projects again. **Verification:** `GET /health` 200 and existing tests
(`mix test`) green.

## RB-DEGRADED-READINESS

**Symptoms:** `GET /ready` returns 503 `{"status":"degraded","degraded":true,"open_circuits":[...]}` while
`GET /health` is 200. **Describe:** liveness is `/health` (200 while the process is up); readiness is `/ready`
(503 when any project breaker is open). **First response:** treat the server as unavailable for new delegations
(`ServerDelegate.check_ready` refuses), but keep it running and let cooldowns expire. **Recovery:**
`POST /v1/projects/:project/circuit/reset` after upstream recovery. **Verification:** `/ready` returns 200
`status: "ready"`.

## Capacity

| Knob | Default | Notes |
|---|---|---|
| `gsd-server` pool workers | 4 per project (env override) | `ChatRuntimeConfig::workers`; ceiling 512 |
| `max_threads` per project | `2 x workers` in the standalone binary | 429 `Capacity` at the cap (counts as a breaker failure) |
| `max_projects` | 64 | registry cap; exceeding returns 429 `too many projects` |
| `ServerConfig::max_in_flight` | 256 (validated cap 65 536) | admission semaphore; 503 + `Retry-After` at the cap |
| `SWARM_MAX_IN_FLIGHT` (swarm surface) | 4 (ceiling 32) | `POST /swarm/dispatch` concurrency; 503 E_CAPACITY when full |
| `SWARM_DRAIN_GRACE_S` | 30 | swarm drain grace on shutdown |
| Bulkhead default limit | 8 per dependency | `gsd-failure::bulkhead`, per-dependency |
| Breaker defaults | threshold 5, cooldown 30 s | `GSD_CIRCUIT_FAILURE_THRESHOLD` / `GSD_CIRCUIT_COOLDOWN_MS` |

## RB-NIF-PANIC

A panic in a Rust NIF no longer aborts the BEAM node: every NIF body runs inside
`gsd_failure::catch_nif`, which maps an unwind to a wire-coded `E-INTERNAL: panic in native call: ...`.
- Detection: `E-INTERNAL` errors from `SwarmControl.Native` / `SwarmControl.Projects`; check
  `GET /api/version` still reports `{"api":"swarm.nif.v1","crate":"..."}` (the version handshake
  also runs at boot in `SwarmControl.Boot.validate!`).
- First response: capture the typed error text; the NIF returned normally so the VM and other
  projects stay up. Restart the affected project (stop/start its runtime) and file the panic
  message. Verify `cargo test -p gsd-failure --test panic_guard` and that no `panic = "abort"`
  profile exists for NIF-reachable crates (HITL-01 remains OPEN).
- Verification: `GET /api/health` 200, `GET /api/projects/<project>/workpool` shows the breaker
  closed.

## RB-SOAK-RESTART

The two-project soak binary records isolation, memory and restart evidence:
`cargo run -p gsd-server --bin soak_two_projects -- --iterations 100` (env
`SWARM_SOAK_BREAKER_DIR` points at a durable breaker directory; default is a temp dir cleaned up
after the run).
- Expected output: one JSON line `{"ok":true,"iterations":N,"projects":["alpha","beta"],
  "messages_checked":2N,"cross_project_leaks":0,"failures":0,"rss_delta_bytes":...,"restart_ok":true,
  "breaker_store_ok":true}` and exit 0. Exit 1 means an invariant failed (`errors` lists them);
  exit 2 means invalid arguments.
- First response on `ok:false`: inspect `cross_project_leaks`, `failures`, `restart_ok`,
  `breaker_store_ok`, `rss_delta_bytes` in the JSON; reproduce with `--iterations 25`.
- Verification: `cargo test -p gsd-server --test soak_two_projects`.

## RB-MERGE-GATE

The merge gate is fail-closed (`swarm/merge_gate.py`, `docs/merge-gate.md`).
- Detection: `evaluate_merge_gate` returns `allowed=false` with reason strings (missing/pending/
  failed required check, Muse unavailable/unparseable/sub-target score, unresolved blocking
  findings, HITL open blocking items, PR not open/mergeable). `prepare_merge` raises `E-POLICY`
  with those reasons, or `E-CONTRACT` for a stale/fenced lease token or invalid strategy.
- First response: read the reasons; fix the named check or wait for Muse to finish; never bypass
  the gate. The single allowed flake re-run is recorded (`flake_reruns_used`, max 1); do not
  re-run green checks. If a lease is held by another holder, wait for expiry (fencing tokens
  increment monotonically) instead of forcing release.
- Post-merge: `verify_post_merge` checks main build/required checks; on failure use the recorded
  `revert_commit` (`Revert PR #<n> merge`).
- Verification: `pytest -q tests/test_merge_gate.py tests/test_merge_lease.py`.

## RB-TRACKER-SYNC

Fixture-only tracker sync (`swarm/tracker_sync.py`).
- Detection: report counts per state (`pending`, `synced`, `conflict`, `failed`,
  `skipped_unavailable`); records carry `external_id`, fingerprints and `error`.
- `CONFLICT`: the remote item differs from the last synced base (human edit). The engine never
  overwrites it; resolve by hand or by answering HITL-06.
- `SKIPPED_UNAVAILABLE` with `BLOCKED-ON-HITL-06`: a non-`fake://` transport was supplied; zero
  calls are made until HITL-06 is answered. Fixture transports (`fake://linear`) perform the
  upserts.
- 429/5xx/offline: retryable codes (`E-CAPACITY`, `E-TIMEOUT`, `E-DEP`) go behind the circuit
  breaker and bulkhead; records stay `PENDING`, persist across restart, and retry once the breaker
  closes. Non-retryable codes mark the record `FAILED`.
- Secrets: `SWARM_TRACKER_TOKEN` and any supplied secrets are redacted (`[redacted]`) from every
  persisted field and error; never paste a token into a record or log.
- Verification: `pytest -q tests/test_tracker_sync.py tests/test_phase_content.py`.
