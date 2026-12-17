---
name: substrate-brief
description: >
  Substrate brief + lease-claim for wave execution. Use at wave start/end to call memory_brief,
  and to claim an N2-QUEUE wave unit via graph_claim with a single-writer TTL lease
  (graph_heartbeat, graph_release, graph_complete). Use when executing queue units one-reviewable-PR-each.
disable-model-invocation: false
---

# Substrate Brief + Lease Claim

Wave execution preamble for N2-QUEUE units (`.planning/N2-QUEUE.md` §2 queue order, §3 units).
Read-only sources: `skills/` layout, `packages/mcp-server/src/mcp.ts`, `packages/mcp-server/src/service.ts`,
`packages/mcp-server/src/lease.ts`, `.planning/N2-QUEUE.md`. No new APIs below; names match those sources.

## Tool results (XML envelope)

<tool_result_envelope>
Substrate MCP calls (`memory_brief`, `graph_claim`, `graph_heartbeat`, `graph_release`,
`graph_complete`) return their own structured results, not registry envelopes. Swarm registry
tool calls return one `<TOOL_ENVELOPE version="1">` per call (`<STATUS>` first;
docs/xml-tag-scheme.md layer 3): never treat `<RESULT>` as success on a non-succeeded status.
</tool_result_envelope>

## When to Use

- Starting or ending a wave unit (e.g. `U9.1`, `U11.1`, `U12.1`): call `memory_brief` first, claim next.
- Claiming exclusive work on one queue unit: single-writer via `graph_claim`.
- Holding work across a long unit: extend via `graph_heartbeat`; finishing via `graph_release` or `graph_complete`.

Don't use for: queue ordering decisions (`.planning/N2-QUEUE.md` §2 owns order); tracker writes; operator eviction (`force`).

## Prerequisites

- Substrate checkout with `packages/mcp-server/src/mcp.ts` and `service.ts`.
- MCP `substrate` server mounted; caller surface token set (swarm surfaces claim with their own token).
- Signed wave assignment naming `graph_id` (`ut-<ts36>-<8hex>`), `node_id`, `session_id`.
- Swarm `session_id` shape: `<AGENT>@<replica>:<graph_id>` (e.g. `A05@r0:<graph_id>`); replica matches `[A-Za-z0-9._-]{1,64}`.

## How to Run

- `memory_brief` inputs: `repo`, `branch`, `graph_id`, `surface`, `if_none_match`, `profile` (`full` | `compact`), `session_id`, `last_trace_id`, `past_trace_ids`. REST twin: `POST /brief` (`ETag`, `X-Substrate-Brief`, `X-Substrate-Trace`, `If-None-Match`).
- `graph_claim` inputs: `graph_id`, `node_id`, `session_id`, `ttl_seconds`, `surface`. Defaults to `SUBSTRATE_LEASE_TTL_SECONDS` (`900`); bounds `30`..`86400` (`MIN_LEASE_TTL_SECONDS`, `MAX_LEASE_TTL_SECONDS`).
- `graph_heartbeat` inputs: `graph_id`, `node_id`, `lease_id`, `ttl_seconds`.
- `graph_release` inputs: `graph_id`, `node_id`, `lease_id` (or operator-only `force` via `SUBSTRATE_OPERATOR_TOKENS`).
- `graph_complete` inputs: `graph_id`, `node_id`, `lease_id`, `state`, `dod` (`summary`, `tests_pass`, `review_pass`), operator-only `force`.

## Procedure

1. Wave start: call `memory_brief` with `repo`, `branch`, `graph_id`, `surface`. Keep `structuredContent.etag`, `state`, `trace_id`.
2. Next `memory_brief` in the same wave: pass held `etag` as `if_none_match` and held ids as `last_trace_id` / `past_trace_ids` (bounded to last 5). `not_modified: true` with no text means keep the copy; `state` `degraded` / `snapshot` (with `failed_sources`, `snapshot_at`) or stale `age_s` is still an answer, not an error.
3. Claim the unit: call `graph_claim` with `graph_id`, `node_id`, swarm `session_id`, `ttl_seconds`. One holder per node (surface AND `session_id`); the `lease_id` is shown once, only to the holder.
4. `claimed: false` means another agent holds it: read the named holder and expiry (never a `lease_id`) and pick up a different queue unit. Do not retry the held node; do not use `force` (operator-only, `force-requires-operator`).
5. While working: call `graph_heartbeat` with `graph_id`, `node_id`, `lease_id` well inside `ttl_seconds`. A lapsed lease reads as free and the next claimant takes over; a dead session releases by doing nothing. On `ok: false` stop the node: `lost` / `expired` means re-claim, `unheld` means claim first, `not-holder` means the token surface is wrong.
6. Finish: `graph_release` (drop lease, node stays open) or `graph_complete` (fenced lease + mark; Linear-linked nodes need `dod` evidence or park at `started_review` with `dod-required`). A lapsed `lease_id` cannot release or close a node another agent has since claimed.
7. Wave end: call `memory_brief` once more for the fresh `etag` / `trace_id` chain before the hand-off; quote `etag` and `trace_id` in the wave record.

## Pitfalls

- Substrate down or store missing: proceed local from the last `memory_brief` text, note the unit as unverified, queue the sync (re-brief + claim on recovery). Never invent brief rows, lease ids, or etags.
- Missing optional binary or degraded source: record `failed_sources` and continue; do not fabricate results.
- `force: true` without an operator token fails closed (`force-requires-operator`); no swarm token is an operator.
- Re-claiming with the same session renews and returns the id; any other surface gets `not-holder` with nothing changed.

## Verification

- `memory_brief` reply carries `etag` (`W/"<32 hex>"`), `state` (`complete` | `degraded` | `snapshot`), `profile`, `trace_id`, `past_trace_ids`.
- `graph_claim` granted reply holds a `lease_id` kept for `graph_heartbeat` / `graph_release` / `graph_complete`; refused reply names holder and expiry, never `lease_id`.
- No writes outside this wave unit; no invented tool or endpoint names; queue order unchanged.
