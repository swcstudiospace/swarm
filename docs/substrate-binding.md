# Substrate binding

How this checkout reaches `substrate-mcp`, and how to prove the server is up.

## Setup

The `substrate` entry in `.mcp.json` is a StreamableHTTP binding:

```json
{
  "mcpServers": {
    "substrate": {
      "type": "http",
      "url": "http://127.0.0.1:7410/mcp",
      "headers": {
        "Authorization": "Bearer ${SUBSTRATE_TOKEN}"
      }
    }
  }
}
```

Environment variables (names only; values live in the environment, never in this repo):

- `SUBSTRATE_URL` — base URL of the substrate server. Default is the loopback
  `http://127.0.0.1:7410`; the MCP endpoint is that plus `/mcp`. A swarm with
  `SUBSTRATE_URL` unset is off: there is no default baked into the binding that
  would point agents at a server anyway.
- `SUBSTRATE_TOKEN` — the calling agent's own bearer token. The `${SUBSTRATE_TOKEN}`
  template in `.mcp.json` is expanded from the process environment when the MCP
  client loads the file, so the file names the token and never holds its value.
  The client resolves the bearer as `SUBSTRATE_TOKEN`, then `SUBSTRATE_TOKEN_FILE`,
  then the per-surface tokens directory.
- `SUBSTRATE_TOKEN_<SURFACE>` (server side, operator-owned) — one variable per
  surface mapping a bearer to a surface. Never set client-side: an agent given
  only the server-side name sends no bearer at all.
- `SUBSTRATE_ALLOW_ANONYMOUS` — whether untokened callers are accepted while no
  surface token is configured. Once any surface token is configured, untokened
  callers are answered with 401.
- `SUBSTRATE_HOST` / `SUBSTRATE_PORT` (server side) — bind address and port.
  Defaults are loopback `127.0.0.1` and `7410`.

### Anonymous vs bearer

`GET /healthz` stays open with no bearer: it carries store reachability and
counters, no lesson or session content. Every other route needs a bearer once
any surface token is configured on the server, even while
`SUBSTRATE_ALLOW_ANONYMOUS=1` on a public-edge request. Authenticated-only
operations (cross-repo operations, skills approve/propose, dead-letter
read/replay, steering, session context, worktree reports) always need an
authenticated surface regardless of the anonymous setting.

### Loopback note

The binding targets the loopback interface (`127.0.0.1`), never a public
origin. Only loopback callers and the configured public origin's host are
accepted; any `Host` header naming anything else is refused. Do not point the
URL at a remote host: the token is sent as an `Authorization` bearer header and
must not traverse the network.

## Verification

Probe the health endpoint (no bearer needed):

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:7410/healthz
```

or run the checked-in probe, which fails closed:

```bash
bash scripts/substrate-healthcheck.sh
```

Expectations for `GET /healthz`:

- `200` — healthy: at least one of the index or Greptime stores answers, and, when
  a ledger is configured, events are actually writable.
- `503` — not healthy: neither store answers, or a deployment that configured a
  ledger cannot write to it (appends are fail-closed, so every event would be
  dropped; the status code, not just the body, reports that).
- Connection refused or timeout — the server is not listening (not started, wrong
  port, or bound elsewhere). The healthcheck script reports this as a failure
  with the refusal, never as healthy.
- The JSON body carries the `index`, `greptime` and `eventsWritable` booleans the
  status code is derived from, plus plane/breaker detail. A monitor watching only
  the status code still sees the fail-closed ledger state.
