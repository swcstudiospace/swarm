# GSPL Loop Contract → Continuum Kernel — shared conversion contract

**Contract version 1.0.0** · Kernel spec 1.0.0 · Phase machine 1.1.0
Machine-readable face: `gspl-continuum-contract.json` (same directory in each
worktree; sha256 recorded in the Wave 4 phase record — the two vendored
copies must stay byte-identical; divergence is a fork and a defect).

## Why one contract

Substrate and Swarm already share one contract in the estate: the GSPL Loop
Contract. Substrate hosts the registry in Postgres
(`loop-contract-registry.ts`, digest-checked artefacts); Swarm carries the
same tables in-repo (`loop_contract_registry.json`) and treats Substrate
hosting as "a transport swap" (`swarm/loop_contract.py`). Wave 4 therefore
converts **one contract with two faces**, not two contracts:

- **Substrate face (S1):** the GSPL Loop FSM — `PHASE_QUEUED → … →
  PHASE_AUDITED` with the `PHASE_BLOCKED` detour and the
  `PHASE_IN_REVIEW → PHASE_EXECUTING` rework loop; transitions travel as
  `loop.transition` events (GreptimeDB ledger; graph state is a projection
  upserted into `graph_nodes`).
- **Swarm face (W2):** the Phase State Store — stage/verdict/hold
  vocabulary in `scheduler_ports.py` `LEGAL_TRANSITIONS`, written by
  `phase_state_store.py` (`INSERT OR REPLACE` current rows; history only as
  emitted `loop.transition` events). Its guards are the estate's strongest:
  `passed` requires a 64-hex `verifier_digest`, leaving
  `blocked_hold`/`conflict_hold` requires a `ruling_ref`.

## The mapping in one paragraph

One kernel node per GSPL phase instance. `PHASE_QUEUED`/`undiscussed` are
`proposed`; every working state is `active` (moves inside `active` are
documented no-ops at kernel granularity); `human_needed` is `gated` with
the awaiting detail as the gate question; `PHASE_BLOCKED`, the hold kinds,
`gaps_found` and `failed` are `held` — entered via `BLOCK`/`HOLD` with the
**origin state recorded**, exited via `RESUME` to that origin and nowhere
else; the rework edges are a recorded scope reset
(`HOLD(kind=rework)` → `REPROPOSE` → `ACTIVATE`), never a cycle; and the
audit pass / `passed` verdicts are `LAND`, landing only behind a
continuum receipt that cites the native evidence. Full state map and event
rules: the JSON face of this contract.

Node identity is **injective**: alphanumerics pass through and every other
character is encoded as `-<4-hex>-` (`.` → `-002e-`, whitespace → `-0020-`),
never a plain `-` replacement, so `14.4`, `14 4` and `14-4` never collide.

Swarm phase `LAND` is **not adapter-seeded**: an independent
`swarm-phase-verifier` writer must first mint a pre-existing receipt with id
`rcpt-swarm-<sanitised correlation>-<sanitised phase>-<verifier_digest[:32]>`,
`correlation_id` bound to the phase correlation, and `detail` citing the full
64-hex `evidence.verifier_digest` (plus `accepted_by=user` for every `debt[]`
entry on `passed_with_recorded_debt`). The adapter only verifies that receipt.
`GATE_APPROVE`/`RESUME` likewise require a pre-existing, newly presented,
single-use human/external ruling receipt bound to the node's
correlation/subject and minted for the current gating episode.

## The two anti-patterns this contract kills

1. **Blocked amnesia (Substrate).** `PHASE_BLOCKED` "does not remember
   where it came from" and may resume into any working state. Under this
   contract the origin is recorded on entry and `RESUME` returns there —
   the GSPL resume target becomes intra-active detail, not a choice.
2. **Optional evidence (Substrate) / side-channel evidence (both).**
   Substrate's `evidence_refs` is optional/default-empty and no ref must
   resolve; Swarm's digest/ruling guards are real but live only in the
   local writer. Guard **G1** hardens both into the kernel rule at the
   mirror path: no resolvable receipt, no LAND — the refusal is recorded,
   never mirrored as a transition.

## Strangler posture (both faces)

The adapters dual-write: the local loop keeps running exactly as before
(flag-gated, fail-soft, store-and-forward outbox when the plane is down),
and the kernel ledger + flow accumulate the continuum truth beside it. A
face's loop may retire only where its adapter passes conformance K1–K10;
retirement is recorded in Wave Z's ledger, not taken in this wave.
