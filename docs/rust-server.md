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

## Tests

```sh
cargo test -p gsd-server
```

`tests/server_routes.rs` drives the router in-process (no socket): health, thread creation and its
duplicate `409`, message submission, polling the result until the payload echoes back, and thread
cancellation.
