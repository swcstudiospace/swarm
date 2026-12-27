# Phoenix control plane (multi-project chat threads)

`elixir/swarm_control` is a Phoenix JSON control plane over the Rust chat-thread runtime. It exposes
projects, per-project chat threads, message tickets and circuit-breaker state while all state and
execution stay in Rust. It is **opt-in**: nothing in the swarm runtime talks to it unless
`SWARM_PHOENIX_URL` is set, and unsetting that variable is the rollback.

## 1. Architecture

```
HTTP client (swarm/phoenix_client.py, omp/src/phoenix.ts)
  -> SwarmControl.Endpoint (Bandit, loopback 127.0.0.1:4041)
  -> SwarmControl.Router (JSON parsers + SwarmControl.Auth bearer plug)
  -> SwarmControl.ProjectController
  -> SwarmControl.Projects (context, Jason decoding, E-* -> HTTP status mapping)
  -> SwarmControl.Native (Rustler NIF, crate gsd_nif in crates/gsd-nif)
  -> gsd-server projects::ProjectRegistry
  -> gsd-pool ChatPool
```

The PyO3 path is separate and does not cross Elixir: `swarm._native` (crate `gsd-python`) binds the
same Rust pool directly into Python for the stdlib-only runtime (`swarm/`). The Phoenix path exists
for multi-project isolation and HTTP clients (omp, other terminals); both paths rest on the same
Rust crates.

Two clients speak the HTTP API:

| Client | File | Notes |
|---|---|---|
| Python | `swarm/phoenix_client.py` | Stdlib only; loopback-only, no redirects, 1 MiB response cap, `timeout` seconds (default 5.0) |
| omp / TypeScript | `omp/src/phoenix.ts` | Fire-and-forget trigger from `before_agent_start` steering and `/swarm` dispatch; 2 s abort per request; never throws |

`PhoenixClient.trigger(project, payload=...)` opens the project's thread (tolerating `409` when it
already exists) and submits one message ticket. `triggerPhoenix({task, workspace, ...})` in omp does
the same with one `omp.trigger` JSON payload (`{kind, task, workspace}`) on the project derived from
the workspace basename.

## 2. Endpoints

All routes serve JSON. `/api` routes require `Authorization: Bearer <token>`; the expected token is
`SWARM_PHOENIX_TOKEN`, else `config :swarm_control, :api_token`. With neither set the plug fails
closed: every `/api` request answers 401, so the control plane never runs unauthenticated.

| Method | Path | Body | Success | Notes |
|---|---|---|---|---|
| `GET` | `/health` | — | `200 {"status":"ok"}` | No auth required |
| `GET` | `/api/projects` | — | `200 {"projects":[...]}` | Project summaries |
| `DELETE` | `/api/projects/:project` | — | `200 {"removed":bool}` | Removes the project |
| `POST` | `/api/projects/:project/threads` | `{"id","subagent_type"}` | `201 {"id"}` | `409` when the thread exists |
| `DELETE` | `/api/projects/:project/threads/:thread` | — | `200 {"deleted":true}` | Removes/cancels the thread |
| `POST` | `/api/projects/:project/threads/:thread/messages` | `{"msg_id","session_id","payload"}` | `202 {"msg_id","thread_id","outcome"}` | `payload` is a string |
| `GET` | `/api/projects/:project/threads/:thread/messages/:msg_id/result` | — | `200 {"payload"}`, `{"failed"}`, `{"cancelled":true}`, or `202 {"pending":true}` | `404` for an unknown ticket. Deprecated polling endpoint (HITL-11): kept, counted by `GET /api/polling-hits`, answers `Deprecation: true` |
| `GET` | `/api/polling-hits` | — | `200 {"endpoint":"get_result","route":"...","hits":n,"deprecated":true,"removal_rule":"..."}` | HITL-11 removal proof for the deprecated polling endpoint; `hits:0` over the deprecation window (or HITL confirmation) is the removal precondition |
| WS | `/socket` topic `loop:transitions` | join `%{"last_seq":n,"token":"..."}` (connect param) | pushes `loop.transition {"seq":n,"record":{...}}`; join reply `{"last_seq":n}` | Streams `loop.transition` runlog events with reconnect cursor `last_seq` (absent = replay all retained); rotation gaps push `loop.transition.gap` first; invalid cursor rejects the join. Same bearer token as `/api` (connect param `"token"`, fail-closed) |
| `GET` | `/api/projects/:project/circuit` | — | `200` circuit snapshot | Per-project breaker |
| `POST` | `/api/projects/:project/circuit/reset` | — | `200 {"reset":true}` | Closes the breaker |
| `POST` | `/api/projects` | `{"name":"..."}` | `201 {"name","state","transitions"}` | Creates and starts a supervised project runtime; `400` invalid name, `409` already exists |
| `GET` | `/api/project-runtimes` | — | `200 {"runtimes":[...]}` | Supervised project runtimes (sorted by name) |
| `GET` | `/api/projects/:project/status` | — | `200 {"name","state","transitions"}` | `404` for an unknown runtime |
| `POST` | `/api/projects/:project/pause` | — | `200 {"name","state":"paused","transitions"}` | `409` invalid transition |
| `POST` | `/api/projects/:project/resume` | signed control entry, action `resume` | `200 {"name","state":"running","transitions"}` | `403` unsigned; `409` invalid transition |
| `POST` | `/api/projects/:project/stop` | — | `200 {"name","state":"stopped","transitions"}` | `409` invalid transition |
| `GET` | `/api/version` | — | `200 {"api":"swarm.nif.v1","crate":"<version>"}` | Native handshake payload (auth required) |
| `GET` | `/api/projects/:project/workpool` | — | `200 {"name","runtime_state","transitions","breaker":{...}}` | Runtime state plus native breaker summary (`state`, `live_tickets`, ...); `404` unknown project |
| `GET` | `/api/hitl/queue` | — | `200 {"configured":bool,"open_blocking":n,"items":[...]}` | OPEN blocking items from the HITL ledger JSON; missing file -> `configured:false`; malformed -> `503 E-CONTRACT` |
| `POST` | `/api/hitl/queue/:item_id/answer` | `{"answer":"...","approver":"...","issued_at":"...","approver_proof":"..."}` | `200 {"item_id","answer","approver","idempotency_key","seq","prev_hash","hash","already_recorded"}` | `approver_proof` is the lowercase hex HMAC-SHA256, under the approver's key in `SWARM_CONTROL_MUTATION_APPROVER_KEYS`, of the canonical JSON `{"answer":"...","approver":"...","issued_at":"...","item_id":"..."}` (this key order, no spaces, trimmed values; `issued_at` is ISO 8601, at most 300s old); a missing, stale or wrong proof -> `403 E-POLICY` with nothing written. Records the answer through the append-only HITL ledger client (`python3 -m swarm.hitl_queue_answer`; idempotency key `queue-answer:<item_id>`, a retry with a freshly signed `issued_at` returns the winner with `already_recorded:true`; each proof is single-use: it is consumed in the control-mutation replay store (`SWARM_CONTROL_MUTATION_SEEN_PATH`) before the write, so presenting it again inside the 300s window -> `403 E-POLICY`, an unavailable replay store -> `503 E-DEP`, and a write that then fails still burns it: the error says so and the retry signs a fresh `issued_at`); approver outside the allowlist -> `403 E-POLICY` (refusal audited beside the store), unconfigured store/root -> `503 E-DEP` |

Error bodies are `{"error":"E-...: message"}`. Native wire codes map to HTTP statuses: `E-INPUT`
400, `E-NOTFOUND` 404, `E-CONFLICT` 409, `E-CAPACITY` 429, `E-CIRCUIT` 503 (with `Retry-After` and
`retry_after_ms` in the body), `E-POLICY` 403, other codes 400. Clients map `401`/`403` to
`E-POLICY`, `429`/`503` to `E-CAPACITY`, `504` to `E-TIMEOUT`, `400`/`404`/`409` to `E-INPUT` and
anything else to `E-DEP`.

Project names are single path segments (`[A-Za-z0-9._-]{1,64}`, never `.` or `..`); thread,
message, session and subagent identifiers are `[A-Za-z0-9_-]{1,128}`. Both clients reject invalid
values before any request (Python raises `ValueError`; omp sanitises the project name and skips).

## 2a. Boot validation and version handshake

`SwarmControl.Application.start/2` runs `SwarmControl.Boot.validate!/0` before
`SwarmControl.Projects.start/0`. It validates the loopback port (`1..65535`, `{:invalid_port, v}`),
the optional token requirement (`SWARM_PHOENIX_REQUIRE_TOKEN` -> `:token_required`), and the
native handshake from `SwarmControl.Native.version/0`: `api` must equal `swarm.nif.v1` and
`crate` must be non-empty (`:version_mismatch`); a native error becomes
`{:version_unavailable, message}`. Any failure raises at boot (fail closed).

The omp trigger (`omp/src/phoenix.ts`) accepts an optional `jobId`: when present, the message id
is `omp-<first 32 hex of sha256("omp.trigger:" + jobId)>` and the payload carries `job_id`, so
repeated triggers for the same Omp job are idempotent on the server's ticket dedupe.

## 2b. NIF leaf purity and scheduler classification


NIF caller identity: `GSD_NIF_CALLER_PROJECTS` names the comma-separated project allowlist a BEAM
node may access; it is fail-closed when unset. `*` is an explicit single-tenant/test wildcard
(the CI `elixir` job and the README test command set it for tests); production nodes should list their projects explicitly.

The Rustler edge is split: `crates/gsd-nif` (the NIF entry) delegates pure bounded helpers to the
leaf crate `crates/gsd-nif-core` (dependencies: `serde_json` only; no PyO3, no tokio net/io, no
global mutable state): `tagged` (`catch_unwind` -> `E-INTERNAL: panic in native call: ...`),
`version_payload`, `validate_project_name`, `check_id`/`check_payload_len` caps (`thread_id`,
`msg_id`, `session_id`, `subagent_type` <= 256 bytes; payload <= 1 MiB), `parse_bounded_json`
(depth <= 8, bytes <= 1 MiB).

Scheduler classification (HITL-02 option a): only `version/0` (pure, bounded, lock-free) runs on a
normal scheduler. `open_thread`, `submit`, `poll`, `cancel_thread` and `delete_thread` declare
`schedule = "DirtyIo"`; `start`, `list_projects`, `project_summary`, `circuit_status`,
`circuit_reset` and `remove_project` declare `schedule = "DirtyCpu"`.

Purity audit:

```sh
python3 scripts/verify_nif_purity.py --json
```

It checks (1) `gsd-nif-core` is a workspace member with no PyO3/tokio/python/rustler dependencies,
(2) no workspace Cargo profile sets `panic = "abort"`, (3) `cargo tree -e features -p gsd-nif-core`
shows no pyo3 and no tokio net/io features, (4) every `#[rustler::nif]` is classified (only
`version` is on the pure allowlist), and (5) `ldd` and `nm -D` on `target/debug/libgsd_nif.so`
show zero libpython/Python symbols.

## 3. Environment variables

| Variable | Read by | Meaning |
|---|---|---|
| `SWARM_PHOENIX_URL` | Python client, omp trigger | Opt-in control-plane base URL (default when enabled: `http://127.0.0.1:4041`). Unset/empty disables the trigger and `PhoenixClient.from_env()` returns `None`. Non-loopback URLs are refused. |
| `SWARM_PHOENIX_ENABLED` | Python `from_env()` | `1` enables the default URL without `SWARM_PHOENIX_URL`. |
| `SWARM_PHOENIX_TOKEN` | Phoenix `Auth`, `SwarmControl.Boot`, both clients | Bearer token for `/api`. In Elixir it overrides `config :swarm_control, :api_token`; empty/absent fails closed (401 on every `/api` route). Clients send `Authorization: Bearer` only when non-empty. |
| `SWARM_PHOENIX_SECRET_KEY_BASE` | Phoenix endpoint | Endpoint secret (>= 64 bytes), read at boot by `config/runtime.exs`; required outside `MIX_ENV=test` (boot fails closed). The test env uses a test-only value. |
| `SWARM_PHOENIX_PORT` | Elixir `config/config.exs` | Loopback listener port, default `4041`. |
| `SWARM_PHOENIX_REQUIRE_TOKEN` | Elixir `SwarmControl.Boot` | `1`/`true`/`yes` makes boot fail closed unless an API token is configured (`:token_required`). |
| `SWARM_HITL_DECISIONS_JSON` | Elixir `GET /api/hitl/queue` | Path to the HITL ledger JSON; overridden by `config :swarm_control, :hitl_ledger_path`. Missing file reports `configured:false`. |
| `SWARM_HITL_LEDGER_STORE` | Elixir `POST /api/hitl/queue/:item_id/answer` | Path to the append-only HITL ledger store (`.jsonl`) the answer helper writes; overridden by `config :swarm_control, :hitl_ledger_store_path`. Unset -> `503 E-DEP`. |
| `SWARM_ROOT` | Elixir `POST /api/hitl/queue/:item_id/answer` | Swarm checkout the python answer helper runs from; overridden by `config :swarm_control, :swarm_root`. Unset -> `503 E-DEP`. The helper also needs `SWARM_HITL_LEDGER_KEY`/`SWARM_SIGNING_KEY` and `SWARM_HITL_APPROVERS` in the process env (store fail-closed / allowlist). |
| `SWARM_LOOP_EVENTS_PATH` | Elixir `loop:transitions` channel + tailer | Path to the runlog `events.jsonl` the channel replays/tails (`loop.transition` records); overridden by `config :swarm_control, :loop_events_path`, else `<SWARM_ROOT>/.swarm/events.jsonl`. Unset -> no replay/live events (channel joins live-only). |
| `SWARM_CIRCUIT_FAILURE_THRESHOLD` | Native tuning (deployment) | Names `config :swarm_control, :swarm, failure_threshold`: consecutive failures before a project's circuit opens (native default `5`). |
| `SWARM_CIRCUIT_COOLDOWN_MS` | Native tuning (deployment) | Names `config :swarm_control, :swarm, cooldown_ms`: open-circuit cooldown before a half-open trial (native default `30000` ms). |
| `GSD_SERVER_TOKEN` | `gsd-server` standalone | Required bearer token; the standalone server refuses to start without it. The NIF path does not read it. |
| `GSD_SERVER_PORT` | `gsd-server` standalone | Listen port, default `7878`. |
| `GSD_SERVER_WORKER_THREADS` | `gsd-server` standalone | Worker threads (`--worker-threads`). |
| `GSD_SERVER_MAX_IN_FLIGHT` | `gsd-server` standalone | In-flight message budget (`--max-in-flight`). |

The two circuit knobs are read by the Elixir config as `config :swarm_control, :swarm` keys
(`failure_threshold`, `cooldown_ms` in `elixir/swarm_control/config/config.exs`); map the
deployment environment variables onto those keys when configuring a release, and leave them unset
to keep the NIF defaults (5 failures, 30 s cooldown). Worker/max thread tuning uses the same
config keys (`worker_threads`, `max_threads`).

## 4. Multi-project isolation

Every route is scoped by `:project`. `SwarmControl.Native` holds one process-global
`ProjectRegistry` (initialised once by the application boot; a second `start/4` is a no-op), and the
registry creates a separate project — its own thread namespace, ticket table and circuit breaker —
per project name. Project names therefore isolate tenants within one VM: deleting one project
(`DELETE /api/projects/:project`) removes only that project's threads and breaker, and a tripped
breaker on one project never rejects work on another. On the client side the project comes from the
workspace basename (`phoenixProjectName`), so two omp sessions in different worktrees target
different projects without any configuration.

## 5. Circuit breaker states

Each project has a three-state breaker around its ChatPool submissions:

| State | Behaviour |
|---|---|
| `closed` | Calls are admitted; consecutive failures increment the counter. |
| `open` | Once consecutive failures reach `failure_threshold`, calls are rejected immediately with `E-CIRCUIT` → HTTP 503 (`Retry-After` seconds and `retry_after_ms` in the body) for `cooldown_ms`. |
| `half-open` | After the cooldown elapses a trial call is admitted; success closes the breaker and resets the failures, another failure re-opens it and restarts the cooldown. |

The snapshot at `GET /api/projects/:project/circuit` reports the state, consecutive failures and
remaining cooldown. `POST /api/projects/:project/circuit/reset` closes it immediately (operator
override after fixing the upstream failure).

## 5.1 Per-project supervision and lifecycle

`SwarmControl.ProjectSupervisor` is a `DynamicSupervisor` that gives every project its own supervised
`SwarmControl.ProjectRuntime` child, registered under its name in the `SwarmControl.ProjectRegistry`
registry (a `Registry` with unique keys; project names are validated strings, never atoms from request
input). Lifecycle states are `running`, `paused` and `stopped`: `running -> paused`, `paused -> running`
and `running | paused -> stopped` are legal; every other move answers `409 {"error":"invalid transition"}`.
While a project is paused or stopped, opening a thread and submitting a message answer
`409 {"error":"project is paused"}` or `409 {"error":"project is stopped"}`; results of earlier messages can
still be polled.
`DELETE /api/projects/:project` also best-effort terminates the project's runtime.

## 5.2 Native lifecycle owner

`SwarmControl.NativeLifecycle` is a supervised GenServer that owns availability of the native
control-plane dependency. At boot it starts the Rust registry and validates the `swarm.nif.v1` wire
version; success enters `:ready`, and a missing or crashing dependency is recorded as
`:degraded` with the reason, attempt/failure counters and `degraded_since_ms` instead of crashing
application boot or returning a silent `None`.

- Telemetry metric `[:swarm_control, :native, :availability]` carries `ready`, `degraded`, `attempts`
  and `consecutive_failures`; transitions emit `[:swarm_control, :native, :degraded]` and
  `[:swarm_control, :native, :recovered]`.
- `GET /health` is `200 {"status":"ok"}` when ready and `503` with explicit degraded state/reason when
  absent; the `/api` pipeline includes `SwarmControl.NativeGuard`, which fails closed with
  `503 E-DEP` (`degraded: true`, `Retry-After`) until the owner recovers.
- Recovery is automatic on `retry_interval_ms` (default 5000 ms) or on demand with
  `NativeLifecycle.retry_now/0`; recovery clears the degraded state and emits the recovered event.
- Tests: `elixir/swarm_control/test/native_lifecycle_test.exs` (degraded/recovered telemetry, crash
  containment, retry timer, health and `/api` 503 fallback).

## 6. Rollback

The control plane is opt-in and removed from the hot path with one variable:

- Unset `SWARM_PHOENIX_URL` (or blank it) and restart the session: `triggerPhoenix` returns
  `{ok:false, skipped:true}` without any network call, the omp hooks and `/swarm` fire nothing, and
  `PhoenixClient.from_env()` returns `None`. The Python scheduler, `gsd-server` and `swarm._native`
  paths are unchanged and do not depend on Elixir.
- Stop `elixir/swarm_control` (`mix phx.server`/`iex -S mix`); clients treat refusal/timeout as a
  best-effort failure and never block or throw.
- The Phoenix application has no state outside its VM (the NIF registry is in-process), so stopping
  it needs no data migration.

## 7. Tests

| Suite | Command |
|---|---|
| Python client (stub HTTP server) | `pytest -q tests/test_phoenix_client.py` |
| omp trigger (Bun stub server) | `cd omp && bun test test/phoenix.test.ts` |
| Elixir ExUnit (Rustler NIF compiled; listener disabled in test env) | `cd elixir/swarm_control && PATH=/opt/elixir-1.17.3/bin:$PATH mix deps.get && PATH=/opt/elixir-1.17.3/bin:$PATH mix test` |

The Elixir suite needs the toolchain under `/opt/elixir-1.17.3/bin` and compiles
`crates/gsd-nif` in debug mode; the ExUnit tests run with `server: false` and the bearer token
`test-token` (`config/test.exs`).
