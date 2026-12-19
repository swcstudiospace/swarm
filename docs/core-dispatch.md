# Core -> Swarm dispatch surface (E15)

Phase 5 enhancement E15 of the Swarm 20-enhancement programme
(P-SPE-20, Wave D / SPE-47424): a gsd-pstack suite entry can dispatch
its execution to Swarm *in code* — the Core gains a programmatic arm,
and the host LLM stops being the de-facto connector for this
direction.

## Verify-first: what already existed (2026-12-19)

The Dec-11 spec entry was written before the Core programme's
Phase 4/5 surfaces landed. Checked against the current trees
(gsd-pstack origin/main `90b186c`; agent-swarm origin/main
`4eeb7ef3`):

**Core already provides** (no parallel surface built here):

- The tool registry: `omp-plugin/registry/tools.json`, 79 tools,
  three of kind `swarm` (`quick-fanout`, `fanout-dispatch`,
  `workflow-stack`), each with a self-describing manifest
  (PR #101, F38).
- Selection + dispatch: `omp-plugin/scripts/runner.py`
  `dispatch()` — match-scoring selection (PR #103, F1), record-
  before-work, and a returned **work order**; dry-run work-order
  previews that persist nothing (PR #103, F2); budget-aware
  scheduling (PR #105, F33).
- A read-only bridge (`core_app/bridge.py`) exposing the registry,
  runs and traces — it never creates a run and never spawns
  anything, by design.

**Core does not provide** the last hop to Swarm:

- `omp-plugin/scripts/subagent_runner.py`: kind `swarm` is
  `HOST_ROUTED_KINDS` — `run_subagent("swarm", ...)` raises
  `SubagentRunnerError` without an injected executor, and no
  executor implementation exists in the repo.
- `omp-plugin/scripts/fanout_dispatch.py`: "It does NOT spawn
  workers: spawning stays with the orchestrator."

**Swarm did not provide** an invoked entry for a Core work order:
`scripts/swarm_mcp.py` is read-only (`swarm_status` / `swarm_health`
/ `swarm_results`), and `swarm/gsd_server_client.py`'s
`swarm_dispatch` targets Swarm's own Rust gsd-server, not
gsd-pstack Core.

## What E15 built (agent-swarm only)

- `swarm/core_dispatch.py` — the invoked surface.
  `parse_work_order` validates a Core work order fail-closed
  against the versioned contract `core.work-order.v1`
  (`swarm/schemas/core.work-order.v1.json` — the exact shape
  `runner._work_order` emits at Core `90b186c`). Only
  `kind == "swarm"` orders are taken; other kinds, malformed
  orders, and rebinds refuse with a typed `CoreDispatchRefused`
  finding (`bad-shape` / `not-swarm-kind` / `binding-mismatch`).
  `dispatch_work_order` records the dispatch in the Task Store:
  one task, deterministic id derived from the Core run id,
  correlation `core-<core run_id>`, agent A01 (the orchestrator
  receives; the work order's `subagent` prose is carried verbatim,
  never parsed into a roster id), landing PLANNED with the full
  Core binding in `notes.core_dispatch` — Core run id, tool,
  workbook reference, and the verification / termination /
  failure contracts carried by reference (the verdict remains
  Core's artefact; consuming it as gate evidence is E16's).
  A caller prompt is recorded hash-only. Re-dispatch of the same
  Core run id is idempotent.
- `scripts/core_dispatch.py` — the stable CLI entry a Core suite
  entry (or a `subagent_runner` executor adapter) invokes:
  `--work-order <file|->`, `--prompt`, `--dry-run`, `--json`;
  exit 0 dispatched / already-dispatched, 1 refused, 2 usage.
- Runlog records on the closed substrate vocabulary (no new
  EVENT_KINDS): `core.dispatch.received` -> `claim`,
  `core.dispatch.refused` -> `warning` (`swarm/substrate_tee.py`
  `TYPE_KINDS`). Ledger writes stay downstream of these verified
  events through the existing tee.

## Deviation from the Dec-11 spec framing

The spec named gsd-pstack as the repo of the dispatch call site.
The call site in Core is a thin adapter onto this entry (Core's
`subagent_runner` executor protocol is
`callable(prompt, skills, timeout_s) -> {output, evidence}`; an
executor that shells to `scripts/core_dispatch.py` satisfies it).
Per this programme's working shape, E15's build lands in
agent-swarm; **no Core code was edited**. The Core-side adapter is
the one remaining counterpart step, named here rather than built
silently into another repo's tree. What is proven below is the full
code path with real Core code on the producing side: Core's own
runner mints the work order, Swarm's entry consumes it — no host
session in the loop.

## Round-trip proof (recorded, 2026-12-19)

Against Core origin/main `90b186c` extracted to a scratch tree,
in a scratch target repo:

```
python3 omp-plugin/scripts/runner.py --repo <target> dispatch \
    --tool fanout-dispatch --prompt "dispatch the fan-out for the E15 proof" --json
-> exit 0; work_order.run_id = run-20261218T232129Z-85fe4926, kind = swarm,
   record_path = .gsd/fanout-dispatch/runs/run-20261218T232129Z-85fe4926.json

SWARM_DIR=<scratch> python3 scripts/core_dispatch.py \
    --work-order <that work_order> --prompt "dispatch the fan-out for the E15 proof" --json
-> exit 0; {"status": "dispatched",
            "correlation_id": "core-run-20261218T232129Z-85fe4926",
            "task_id": "CORE-010df56b5bc5", "state": "PLANNED", ...}
```

The resulting swarm run record is Task Store task
`CORE-010df56b5bc5`: correlation
`core-run-20261218T232129Z-85fe4926`, PLANNED, agent A01,
capability `core.dispatch`, with a `core.dispatch.received`
runlog record under the same correlation (read back through the
store's read-only route after the run). Re-running the second
command returns `already-dispatched` with the same task id.
Live vs recorded: both sides ran as real code from their current
trees; the state on both sides was scratch (scratch Core target
repo, scratch `SWARM_DIR`), so no production run record was
created — the proof is a real execution, not a fixture replay.
Core-side foundation check: Core's own `tests/test_runner.py`,
`tests/test_dispatch_score.py` and `tests/test_subagent_runner.py`
run green against the same extracted origin/main tree (counts in
the E15 phase record).
