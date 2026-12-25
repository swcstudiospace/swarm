# Rust HTTP server (`gsd-server`)

`gsd-server` is a thin HTTP front end over `gsd-pool`'s `ChatPool`. Each route maps to one pool
call; tickets are kept in server state keyed by `(thread_id, msg_id)` so results can be polled.

## Endpoints

| Method | Path | Description | Success |
|--------|------|-------------|---------|
| `GET` | `/health` | Liveness probe | `200 {"status":"ok"}` |
| `POST` | `/threads` | Open a thread. Body: `{"id": "...", "subagent_type": "..."}` | `201 {"id": "..."}` |
| `POST` | `/threads/{id}/messages` | Submit a message. Body: `{"msg_id": "...", "session_id": "...", "payload": "..."}` | `202 {"msg_id": "...", "thread_id": "...", "outcome": "Enqueued"}` |
| `GET` | `/threads/{id}/messages/{msg_id}/result` | Poll a message outcome (waits up to 2s per call) | `200` with one of `{"payload": "..."}`, `{"failed": "..."}`, `{"cancelled": true}`; `202 {"pending": true}` while still running; `404` for an unknown ticket |
| `DELETE` | `/threads/{id}` | Cancel every message on the thread | `200 {"removed": [...], "signalled": [...]}` (each entry `{"thread_id": "...", "msg_id": "..."}`) |
| `POST` | `/swarm/dispatch` | Validate + record a swarm task in the Task Store (see below) | `201 {"task_id": "...", "state": "PLANNED"}` |
| `GET` | `/swarm/tasks/{id}` | Task state read from the Task Store | `200` task row; `404 {"code": "E_NOT_FOUND", ...}` |
| `POST` | `/swarm/tasks/{id}/transition` | Apply one FSM transition. Body: `{"to_state": "...", "reason": "..."}` (`reason` optional) | `200` task row; `400` `E_CONTRACT` illegal transition or reserved reason, `403` `E_POLICY` for the guarded targets `APPROVED`, `CHANGES_REQUESTED`, `RETRY` (use `orch_status --transition`) and for `CLAIMED` past `max_attempts`, `404` unknown task, `503` `E_UNAVAILABLE` without a swarm surface |
| `GET` | `/ready` | Readiness probe (no auth, bypasses admission) | `200 {"status":"ready","degraded":false,"open_circuits":[],"projects":n}`; `503 {"status":"degraded","degraded":true,"open_circuits":[...],"projects":n}` when any project circuit breaker is open |

## Readiness and liveness

`GET /health` is liveness only: it answers `200 {"status":"ok", ...}` while the process runs.
`GET /ready` is readiness: it answers `200 {"status":"ready","degraded":false,"open_circuits":[],"projects":n}`
while no tracked project's circuit breaker is open, and `503` with `degraded: true` and the sorted
`open_circuits` names as soon as one is open. Both probes are unauthenticated and bypass the admission
semaphore; liveness stays 200 through degradation. `ProjectRegistry::open_breakers()` computes the
degraded set.

## Scheduler delegation

The Python scheduler can delegate dispatch admission to this server (`SWARM_SCHEDULER_DELEGATE=gsd-server`):

- before any claim, it requires `GET /health` with `swarm.dispatch == "accepting"` and `GET /ready`
  not degraded (fail-closed `E-DEP` otherwise, check performed before any task is claimed);
- for each admitted pair it calls `POST /swarm/dispatch` (a `409` conflict resolves to the existing
  task row via `GET /swarm/tasks/{id}`);
- transient capacity/timeout refusals (`E-CAPACITY`/`E-TIMEOUT`, HTTP 429/503) skip the task with
  reason `delegate:E-...` so it is retried on the next pass; other refusals abort the run;
- `POST /swarm/tasks/{id}/transition` applies server-side FSM moves through the same Task Store.

## Project isolation (Wave 8)

`crates/gsd-server/src/scope.rs` adds the isolation core:

- `ProjectId` - validated newtype (same rule as `valid_project_name`: 1..=64 bytes from
  `[A-Za-z0-9._-]`, not `.`/`..`). It intentionally implements no `Default`: an absent project
  identity is a compile-time error, never an implicit `"default"`.
- `ScopeAdmission::admit(ProjectId) -> ProjectScope` - the only way to mint a scope handle; every
  `Project` carries an admission-minted `ProjectScope` (`Project::scope()`).
- `ProjectScope::authorize(&other)` - typed `ProjectError::CrossProject { expected, actual }`
  (`E-POLICY: cross-project access denied ...`); HTTP maps it to `403 {"error": ...,
  "code": "E-POLICY", "expected", "actual"}`, and the NIF edge maps the same `ProjectError` via
  `message()`.
- `resolve_project_root` / `ProjectScope::resolve_relative` canonicalize the base root, reject
  symlinked project roots and any canonical path escaping the base root, and reject absolute or
  `..` relative paths (`ProjectError::ScopeEscape`, HTTP `403 E-POLICY`).

Tests: `crates/gsd-server/tests/isolation.rs`.

## Swarm surface (PR-1, SPE-49769)

The same binary also serves swarm dispatch, fronting the existing dispatch path: it validates and
records tasks in the Task Store (`.swarm/tasks.db`, schema owned by `swarm/taskstore.py`); it does
not reimplement scheduling or execution. `GET /health` gains a `swarm` object alongside the
unchanged `status` field: `{"dispatch": "accepting" | "draining" | "unavailable", "in_flight": n,
"max_in_flight": n, "drain_grace_s": n, "refusals": n}`.

`POST /swarm/dispatch` takes the `task.assign` envelope fields — `task_id`, `correlation_id`,
`capability`, `agent`, `title`, optional `acceptance`, `risk_class` (`low`|`medium`|`high`),
`priority` (`P0`–`P3`), and an optional `initial_transition` checked against the Task Store FSM
from `PLANNED`. Validation happens at the boundary: shape checks plus the capability/agent binding
from `agents.json` (the named agent must offer the capability, mirroring `swarm/tool_registry.py`
caller-scope checks). A valid dispatch is recorded by walking the `orch_plan` creation path
(CREATED → VALIDATED → PLANNED, each step audited in the store's `transitions` table) and returns
the task id. Untrusted task text is only ever a bound SQL parameter or a JSON string — never a
shell command, a file path, or an unvalidated state transition.

Every refusal is a typed error `{"error": "...", "code": "..."}` and is recorded (in the surface's
refusal log, counted on `/health`): `E_INPUT` 400 (bad shape), `E_CONTRACT` 400 (illegal FSM
transition), `E_POLICY` 403 (unknown agent / capability not offered), `E_NOT_FOUND` 404,
`E_CONFLICT` 409 (task id already exists), `E_CAPACITY` / `E_DRAINING` / `E_UNAVAILABLE` 503.
There is no silent fallback: if the Task Store cannot be written, dispatch fails closed with
`E_UNAVAILABLE`, and a dispatch is reported successful only when the store holds the task.

On shutdown the swarm surface drains: new dispatches are refused with `E_DRAINING` and the recorded
reason, in-flight dispatches run to completion until the grace elapses, and any still in flight at
grace expiry are reported for the cooperative-cancel path.

Swarm-surface configuration is env-first (`SWARM_*`, existing `GSD_SERVER_*` behaviour untouched):

| Variable | Default | Meaning |
|----------|---------|---------|
| `SWARM_ROOT` | `.` | Repo root holding `.swarm/tasks.db` and `agents.json` |
| `SWARM_TASKS_DB` | `$SWARM_ROOT/.swarm/tasks.db` | Task Store path override |
| `SWARM_AGENTS_JSON` | `$SWARM_ROOT/agents.json` | Agents manifest override |
| `SWARM_MAX_IN_FLIGHT` | `4` (ceiling `32`) | Max concurrent swarm dispatches; at the bound, dispatch refuses with `E_CAPACITY` |
| `SWARM_DRAIN_GRACE_S` | `30` | Drain grace in seconds |
| `SWARM_SCHEDULER_DELEGATE` | `off` | Python scheduler only: `off` or `gsd-server`. `gsd-server` delegates dispatch admission to this server and fails closed at start when `/health`/`/ready` are not acceptable |
| `SWARM_SCHEDULER_PROJECT` | unset | Python scheduler only: optional project name scope for the delegated client (`POST /swarm/dispatch`) |

The standalone binary fails fast at startup when the Task Store or the agents manifest cannot be
opened. Bearer auth (`GSD_SERVER_TOKEN`) applies to the swarm routes unchanged; the bind stays
`127.0.0.1`.

Pool errors map to HTTP statuses: `ThreadExists` → `409`, `Capacity` → `429`, `ShuttingDown` →
`503`, and every other `ChatError` → `400`. Error bodies are `{"error": "<message>"}`.

The submit response's `outcome` is the `SubmitOutcome` variant name: `"Enqueued"` when the message
was queued, `"AlreadyAccepted"` when the same message id was already accepted on that thread.

## Running

The standalone binary requires a non-empty `GSD_SERVER_TOKEN` and exits with an error when it is unset or empty — set it before starting:

```sh
GSD_SERVER_TOKEN=secret cargo run -p gsd-server
```

The server binds `127.0.0.1` on `$GSD_SERVER_PORT` (default `7878`):

```sh
GSD_SERVER_PORT=9000 GSD_SERVER_TOKEN=secret cargo run -p gsd-server
```

All routes except `GET /health` require `Authorization: Bearer [REDACTED]<token>`; requests without it get `401`.

On `Ctrl-C` the server stops accepting new connections and drains in-flight requests, then shuts
the pool down with a five-second grace and exits. Messages that finish within the grace are
flushed; queued messages that have not started are dropped, and messages still running are
abandoned — their tickets complete as failed with `ShuttingDown`. The shutdown report's
`flushed`, `dropped`, `abandoned`, and `cancelled` counts are logged before exit.

The standalone binary uses a one-worker pool with an accept-all budget port (see below).

## No signing keys

This crate never reads signing keys, key material, or seed phrases — not from the environment, not
from files, not from arguments. Budget enforcement is an accept-all stub (`AcceptAllBudget`); it
reserves and releases without consulting any governor or credential. Signing keys never enter Rust
in this repo; the server is a plain translation layer over the pool.


## Soak binary (two-project)

`soak_two_projects` drives two projects ("alpha", "beta") concurrently through `ProjectRegistry`
and prints one JSON line of evidence:

```sh
cargo run -p gsd-server --bin soak_two_projects -- --iterations 100
# optional durable breaker directory:
SWARM_SOAK_BREAKER_DIR=/var/tmp/gsd-soak cargo run -p gsd-server --bin soak_two_projects -- --iterations 100
```

Output: `{"ok":bool,"iterations":N,"projects":["alpha","beta"],"messages_checked":2N,
"cross_project_leaks":0,"failures":0,"rss_delta_bytes":<n|null>,"restart_ok":true,
"breaker_store_ok":true}` (plus `"errors":[...]` when `ok` is false). Exit 0 ok, 1 invariant
failed, 2 invalid arguments. Covered by `crates/gsd-server/tests/soak_two_projects.rs`.

## Tests


```sh
cargo test -p gsd-server
```

`tests/server_routes.rs` drives the router in-process (no socket): health, thread creation and its
duplicate `409`, message submission, polling the result until the payload echoes back, and thread
cancellation.
