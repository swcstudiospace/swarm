# Phase 9 — coverage floors, chaos suite, soak (U35–U37)

Phase 9 closes the program's evidence loop: measure how much of the gated
surface is actually tested (U35), prove the swarm survives the faults it is
designed to survive (U36), and prove it survives them repeatedly, over a
bounded window, without leaking state (U37). The three units are
file-disjoint by design — floors, chaos tests, and the soak harness share no
file — and none of them is a per-PR gate except the floors report described
below.

> **Honest state (read this first).** No surface is baselined yet. This repo
> has **no coverage tooling today**: no `coverage.py`/pytest-cov configuration,
> no lcov producer, and no `fail_under` setting anywhere in the tree. Every
> floor in `coverage-floors.json` therefore starts as `null`, which means
> *not-yet-baselined* — not zero, not passing. The floors only start to bite
> after the first measured baseline lands (see “Taking a baseline”). Until
> then the CI report says so, visibly, on every run. Inventing a number to
> fill a `null` in is a falsified baseline and is never acceptable.

| Unit | Artifact | Cadence | Blocking? |
| --- | --- | --- | --- |
| U35 coverage floors | `coverage-floors.json` (repo root), `scripts/coverage_floors.py` | Every PR (CI `coverage` job, report + enforcement for baselined surfaces) | Only a baselined surface below its floor fails |
| U36 chaos suite | `tests/test_chaos.py` | Nightly (also runnable locally) | Nightly job only; not per-PR |
| U37 soak | `scripts/swarm_soak.py`, soak report | Nightly, bounded window starting at 2 h | Nightly job only; never per-PR |

## U35 — Coverage aggregation and floors

### What exists

- **`coverage-floors.json`** at the repo root is the single floors file for
  all surfaces. One entry per surface, shaped like:

  ```json
  {
    "version": 1,
    "surfaces": {
      "python": { "baseline": null, "floor": null, "report": "coverage.json" },
      "rust":   { "baseline": null, "floor": null, "report": "lcov.info" },
      "ts":     { "baseline": null, "floor": null, "report": "coverage/lcov.info" }
    }
  }
  ```

  `baseline: null` together with `floor: null` is the *not-yet-baselined*
  state. It is a deliberate, visible value — never an invented number,
  never silently treated as 0 % or 100 %.

- **`scripts/coverage_floors.py`** aggregates the per-surface reports into
  one coverage report: the Python surface from a coverage.py JSON export
  (`coverage.json`) and the Rust/TypeScript surfaces from lcov-format
  files (`lcov.info`, `coverage/lcov.info`). It normalises each surface
  to a measured percentage, compares it with that surface's floor, and
  prints the per-surface outcome. It takes the standard script flags
  (`--task-id`, `--correlation-id`, `--root`, `--json`, `--dry-run`) plus
  `--config <path>` (default: `coverage-floors.json` under `--root`), and
  exits 1 only for a baselined surface below its floor — otherwise it is
  ok-with-notes, the notes carrying every `not-yet-baselined` surface.

### Semantics: null is not a pass

| Surface state | CI `coverage` job behaviour |
| --- | --- |
| `floor` is `null` (not-yet-baselined) | Reported **visibly** as `not-yet-baselined` in the step output. This is neither a pass nor a fail of that surface: the leg does not claim coverage it never measured (never a vacuous pass), and it does not block the PR on a floor that does not exist yet. |
| `floor` is a number, measured ≥ floor | Surface passes; measured value and floor are both printed. |
| `floor` is a number, measured < floor | **The leg fails**, naming the surface, the measured value, and the floor. Enforcement applies *only* to baselined surfaces — an unbaselined surface can never fail the build, and a baselined one can never be skipped. |
| A surface's report file absent | Noted in the output, never treated as measured coverage; a baselined surface cannot pass on a report nobody produced |

### Ratchet: upward only, with evidence

Floors move in one direction:

1. A floor may only be **raised**, and only in the PR that measures the new
   baseline — the same PR carries the coverage report that justifies the
   number and the tests that produce the coverage.
2. Lowering a floor is not an implementer edit. It needs an explicit
   decision (A01/human) recorded with the change, e.g. because justifying
   tests were deliberately removed.
3. Setting a floor above the measured baseline, or filling a `null` with an
   unmeasured number, fails review: the floor must equal (or trail) a
   measured value from the measuring PR.

### Taking a baseline (where tooling exists)

Because no coverage tooling is in the repo today, the first baseline for a
surface is a small tooling PR of its own:

1. Add the surface's coverage tooling (for Python: `coverage.py` or
   pytest-cov; for an lcov surface: the ecosystem's lcov exporter) and run
   the surface's existing test suite under it. Do not write new tests just
   to inflate the first number — the baseline is what the current suite
   actually covers.
2. Export the report in the aggregator's format (`coverage.json` for
   Python, `lcov.info` for lcov surfaces) and run
   `python3 scripts/coverage_floors.py` to get the measured percentage.
3. In the same PR, set that surface's `baseline` and `floor` in
   `coverage-floors.json` to the measured value, and include the report
   (or a link to the CI artifact holding it) so a reviewer can reproduce
   the number.
4. From that PR on, the surface is enforced: a later drop below the floor
   fails the CI `coverage` job.

Surfaces without tooling stay `null` and keep reporting
`not-yet-baselined`. That is the correct state, not a gap to paper over.

## U36 — Chaos / fault-injection suite

`tests/test_chaos.py` is a named, repeatable fault-injection suite built on
the existing store, handover, and results APIs at unit scale — it injects
faults into in-process fixtures, not into a live swarm, and needs no
external services. It runs on the **nightly** cadence (and can be run
locally with `python3 -m pytest tests/test_chaos.py`); it is not a per-PR
gate.

Each case is a named test with one invariant. The suite is green only when
every invariant holds:

| # | Case (test name) | Fault injected | Invariant |
| --- | --- | --- | --- |
| 1 | Worker killed mid-task (`test_chaos_worker_killed_mid_task_lease_expiry`) | The worker holding a task's lease dies without releasing it | The lease-expiry path reclaims the task; the task is re-dispatchable and no state is left half-written |
| 2 | Lease expires during handover emit (`test_chaos_lease_expires_during_handover_emit`) | A handover's lease lapses while the bundle is being emitted | No duplicate delivery and no lost bundle: the receiver sees the handover exactly once, or the emit is cleanly retryable |
| 3 | Disk-full simulated during build (`test_chaos_disk_full_during_build`) | The build/write path hits a simulated disk-full (config-override simulation, never a real filled disk) | Work queues instead of corrupting: nothing partially written is treated as complete, and queued work proceeds once space returns |
| 4 | Duplicate delivery of one unit (`test_chaos_duplicate_delivery_idempotent_intake`) | The same unit is delivered twice to intake | Idempotent intake: same verdict, one effect — the second delivery changes nothing |
| 5 | Scheduler restart with in-flight leases (`test_chaos_scheduler_restart_inflight_leases`) | The scheduler restarts while leases are outstanding | Recovery reconciles from durable state; completed units are **not** re-executed, and in-flight units resume or are reclaimed via lease expiry |

A failing chaos case names its owning mechanism (lease, handover, intake,
or scheduler recovery) — that owner is where the fix lands. The chaos suite
is evidence for those mechanisms; it does not patch them.

## U37 — Soak

`scripts/swarm_soak.py` runs the swarm against itself in a loop: synthetic
selfhost iterations that reuse the existing selfhost dry-run path
(`scripts/swarm_run.py --dry-run` — canned agent results, no real agent
sessions, no signing keys, no production writes) over a **bounded window
starting at 2 h**, on the **CI-nightly** cadence. It is never a per-PR job:
a 2 h run has no place in PR feedback.

The canonical nightly invocation bounds the window at 2 h (`--seconds
7200`); `--iterations N` (default 3), `--brief`, `--pattern` and
`--risk-class` shape the synthetic workload, `--out PATH` writes the
evidence JSON (otherwise it goes to stdout with `--json`), alongside the
standard `--task-id` / `--correlation-id` / `--root` / `--dry-run` flags:

```bash
python3 scripts/swarm_soak.py --seconds 7200 --json [--out PATH]
```

The soak report asserts these end invariants over the whole window:

| Invariant | Meaning | On failure |
| --- | --- | --- |
| No leaked leases | Every lease taken during the soak is released, completed, or expired by the end; none is held by a dead holder | Returns to the lease mechanism (U31) |
| No orphaned worktrees | Every worktree created is registered and removed, or still accounted for in the registry. **Report-only if deletion was refused**: when the underlying outcome refused deletion, the invariant is checked against the registry and reported, not asserted as a deletion | Returns to the worktree registry (U17) |
| Verdict counts reconcile | The number of verdicts recorded equals what the attempt history accounts for — no verdict without an attempt, no finished attempt without its verdict | Returns to the gate/results mechanism (U32) |

A failed invariant names its owning unit (lease / registry / gate, per the
table) in the report; the soak itself fixes nothing. Soak length changes
only by a recorded decision backed by prior soak data — 2 h is the starting
bound, not a number to quietly grow or shrink in the workflow file.

## Cadence summary and current state

- **Per PR:** the U35 floors step on the CI `coverage` job — report for every
  surface, enforcement only where a floor is baselined.
- **Nightly:** the U36 chaos suite and the U37 2 h soak.
- **Today:** U35's floors file and aggregator exist as specified above with
  every `baseline` and `floor` `null`; no surface is baselined because no
  coverage tooling exists in the repo yet. The first baseline is a future
  surface (see “Taking a baseline”), after which that surface's floor
  starts to bite. Reporting `not-yet-baselined` until then is the system
  working as designed — the one unacceptable outcome is a green coverage
  claim nobody measured.
