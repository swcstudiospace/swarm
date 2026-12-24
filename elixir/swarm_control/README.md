# SwarmControl — Elixir/Phoenix control plane

Phoenix JSON control-plane API over the multi-project Swarm runtime. It exposes
projects, chat threads, message-ticket results and circuit-breaker state, while
all state and execution live in the Rust control plane.

## Architecture

```
HTTP client
  -> SwarmControl.Endpoint (Bandit, loopback :4041)
  -> SwarmControl.Router (JSON parsers + bearer auth)
  -> SwarmControl.ProjectController
  -> SwarmControl.Projects (context, JSON decoding, error mapping)
  -> SwarmControl.Native (Rustler NIF in ../../crates/gsd-nif)
  -> gsd-server ProjectRegistry -> ChatPool
```

The NIF is loaded through Rustler (`crate: :gsd_nif`, debug mode). A native
start failure aborts application boot. Native state is process-global, so
project names isolate tenants within one VM.

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Liveness; no auth required. Returns `{"status":"ok"}`. |
| GET | `/api/projects` | List known projects and summaries. |
| DELETE | `/api/projects/:project` | Remove a project. |
| POST | `/api/projects/:project/threads` | Open a thread. Body: `{"id","subagent_type"}`. Returns 201 `{"id"}`. |
| DELETE | `/api/projects/:project/threads/:thread` | Delete a thread. Returns `{"deleted":true}`. |
| POST | `/api/projects/:project/threads/:thread/messages` | Submit a message. Body: `{"msg_id","session_id","payload"}`. Returns 202 `{"msg_id","thread_id","outcome"}`. |
| GET | `/api/projects/:project/threads/:thread/messages/:msg_id/result` | Poll a ticket: 202 `{"pending":true}`, 200 `{"payload"}` / `{"failed"}` / `{"cancelled":true}`, or 404 for an unknown ticket. |
| GET | `/api/projects/:project/circuit` | Circuit-breaker snapshot. |
| POST | `/api/projects/:project/circuit/reset` | Reset the circuit breaker. Returns `{"reset":true}`. |

All `/api` routes require `Authorization: Bearer <token>`; the endpoint fails
closed (401 on every `/api` route) when neither `SWARM_PHOENIX_TOKEN` nor
`config :swarm_control, :api_token` is set. Native errors are mapped to HTTP status codes
(`E-INPUT` 400, `E-NOTFOUND` 404, `E-CONFLICT` 409, `E-CAPACITY` 429,
`E-CIRCUIT` 503 with `Retry-After` and `retry_after_ms`, `E-POLICY` 403).
Other wire codes map to 400.

## Environment variables

| Variable | Description |
|---|---|
| `SWARM_PHOENIX_TOKEN` | Bearer token for `/api`; overrides `config :swarm_control, :api_token`. If both are unset or empty the API fails closed (401 on every `/api` route). |
| `SWARM_PHOENIX_SECRET_KEY_BASE` | Endpoint secret (>= 64 bytes), read at boot by `config/runtime.exs`; required outside `MIX_ENV=test` (boot fails closed). The test env uses a test-only value. |
| `SWARM_PHOENIX_PORT` | HTTP port for the loopback listener; defaults to `4041`. |
| `GSD_NIF_CALLER_PROJECTS` | Comma-separated project allowlist the BEAM node may access through the NIF; fail-closed when unset; `*` is an explicit single-tenant/test wildcard. |

Native tuning can be set with `config :swarm_control, :swarm` keys
`worker_threads`, `max_threads`, `failure_threshold`, `cooldown_ms`; unset
values use the Rust defaults.

## Running

```bash
cd elixir/swarm_control
PATH=/opt/elixir-1.17.3/bin:$PATH mix deps.get
PATH=/opt/elixir-1.17.3/bin:$PATH GSD_NIF_CALLER_PROJECTS="*" SWARM_PURE_PYTHON=1 mix test
```

`mix test` compiles the Rustler NIF (debug build of `crates/gsd-nif`) and runs
the ExUnit HTTP suite with the listener disabled (`server: false`).
