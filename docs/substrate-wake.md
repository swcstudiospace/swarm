# Substrate -> Swarm wake & steering channel (E5)

`swarm/substrate_wake.py` is the push direction of the Swarm <-> Substrate
pair: a running or waiting swarm can be woken and steered by fabric events
instead of only pulling context at run start.

## Surfaces consumed (all pre-existing in agent-substrate; no counterpart change)

| Surface | Door | Notes |
|---|---|---|
| Work-order queue read | MCP `actions_queue` | the index table is the truth |
| Claim (first-claim-wins) | MCP `actions_work_order_claim` | one conditional update on the stored record; stale claims (past the surface's window) may be reclaimed and the reply says so |
| Close | MCP `actions_work_order_complete` / `actions_work_order_fail` | standing claimant only |
| Wake hint | `pg_notify` on `actions_work_orders` -> the substrate queue watcher's wake-signal file (`SWARM_ACTIONS_WAKE_FILE`) | a hint, never the record; without a file the consumer re-reads the queue on a bounded poll |
| Steering notes / HTIL answers | MCP `events_query` over the ledger, actions `loop.steering-directive` / `loop.htil.answer` on kind `note` | E6's HTIL answers ride this same poll |

Claim semantics are the queue's own (first-claim-wins, fencing as the
surface defines); this module transports them and defines none of its own.
No new event kinds: run-side records are swarm runlog types
(`substrate.wake.claimed` -> `claim`, `substrate.wake.completed` -> `note`,
`substrate.wake.failed` -> `warning`, `substrate.steering.observed` ->
`note` in `substrate_tee.TYPE_KINDS`) with the fabric actions in the payload.

## Consumer shape (for E6)

`WakeConsumer` offers `queue()`, `claim()`, `complete()`, `fail()`,
`wait_for_order()` (blocks; returns the winning `ClaimOutcome` or `None` on
timeout; an `off` integration surfaces at once), `poll_steering()` /
`wait_for_steering()` (each note delivered exactly once per consumer and
recorded as `substrate.steering.observed` in the run record). Outcomes are
typed (`claimed` / `refused`+rule / `unavailable` / `off`); nothing raises
into a run.
