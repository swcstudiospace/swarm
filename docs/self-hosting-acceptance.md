# Self-hosting acceptance harness

## Purpose

The swarm eats its own cooking. The acceptance gate for the swarm itself is not a unit test, a mocked
dispatch, or a reviewer's reading of the runner's code: it is a **real meta-task driven through this
swarm's own runner** — planned, scheduled, gated, and recorded by the same machinery a user's task
faces. If the swarm cannot plan and complete a task about itself, through its own path, it is not
accepted, whatever the narrower tests say.

The harness is `scripts/swarm_selfhost.py`. It takes a brief, plans it into a task DAG, runs that DAG
with the swarm runner in dry-run mode, and adjudicates the recorded outcome. This document freezes its
CLI, states what a pass does and does not prove, and records the gate rule (§8.4) that makes the
harness the first acceptance gate for future meta-refactors.

## Frozen CLI

```bash
python3 scripts/swarm_selfhost.py [--brief TEXT] [--pattern feature] [--out PATH] [--json]
```

| Option | Meaning |
| --- | --- |
| `--brief TEXT` | The meta-task brief to plan and run. At milestone close this is seeded fresh from the live milestone's needs (see "Running it at milestone close"). |
| `--pattern feature` | The `orch_plan` pattern used to decompose the brief. `feature` is the default full path: requirements → architecture/UX → data → backend/frontend → gates → build → release → observability/docs. |
| `--out PATH` | Where the evidence record is written. |
| `--json` | Emit the evidence as JSON (the fields below) instead of, or in addition to, the human-readable summary. |

The CLI is frozen: these flags, their meanings, and the evidence fields below do not change without a
new acceptance decision. Callers — milestone-close checklists, CI, and future meta-refactors — may
rely on them as written.

### Exit code and evidence

The process exits `0` **if and only if every task in the planned DAG reaches `DONE`**. Any other
terminal state — `BLOCKED`, `FAILED`, a gate refusal, or a task that never completes — is a non-zero
exit. There is no partial pass.

With `--json`, the evidence record carries exactly these fields:

| Field | Meaning |
| --- | --- |
| `correlation_id` | The single correlation id minted for this harness run. Every task, event, and result on the path carries it. |
| `tasks` | One `{id, state}` entry per planned task, with the task's final recorded state. A pass is this list with every `state` equal to `DONE`. |
| `correlation_ids_seen` | Every correlation id observed in the run's events and results. On a clean run this is exactly the run's own `correlation_id`; a foreign or missing id here is a finding, not a footnote. |
| `blocked_reasons` | The concrete reasons recorded for any task that stopped short of `DONE`. Empty on a pass; on a failure these are the adjudication (see below), quoted, never summarised away. |

## What runs on the path

A harness run exercises the real orchestration path end to end, in this order:

1. **`orch_plan` DAG.** The brief is decomposed by `scripts/orch_plan.py` under the selected pattern
   into the same typed task DAG a user brief produces — same capabilities, same agents, same
   dependency edges, same gates attached by risk class. The meta-task is not a special graph.
2. **`swarm_run --dry-run`.** The DAG is executed by `scripts/swarm_run.py --dry-run`: the real
   scheduler walks the DAG, dispatches each ready task, applies each result, and advances the
   lineage as tasks complete. Dry-run substitutes canned agent results for live model sessions
   (see "Honest limits"); the scheduling, dispatch, result-application, and state machinery is the
   production code path, not a simulation of it.
3. **The swarm's own gates, with a throwaway signing key.** Gate tasks on the DAG (quality, review,
   security, release, per the pattern and risk class) run the swarm's own gate scripts, and their
   verdicts are signed with a throwaway signing key minted for the harness run and discarded with
   it. No production or developer signing key is used, and no verdict from a harness run is evidence
   about real work — the point is that the gate *machinery* (run the script, sign the verdict, apply
   it in the Task Store, stop on refusal) executes exactly as it does for a user task.
4. **Phase 6 correlation ids in events and results.** Every event the runner emits and every result
   it applies carries the run's `correlation_id`. The harness collects these into
   `correlation_ids_seen`, so a pass also proves the correlation plumbing: one id, minted once,
   visible at every hop, with no task silently running under another run's id.
5. **Taskstore lineage of children completing.** Each planned child task is recorded in the Task
   Store under the run's correlation id, transitions through its states as the runner dispatches and
   completes it, and finishes `DONE`. The `tasks` evidence is read back from those records: a pass
   is the lineage itself completing, not the harness asserting that it would.

## Adjudication

The meta-task faces **the same gates a user task faces** — the same gate scripts, the same signed
verdicts, the same rule that a gate refusal or a `BLOCKED` task stops its dependents. Nothing on the
harness path is exempted, downgraded, or pre-approved because the task is about the swarm itself.

Adjudication is honest by construction:

- Exit `0` means every task is `DONE`. Nothing else is called success.
- A `BLOCKED` or failed task stops the run honestly: the harness exits non-zero and reports the
  recorded reasons in `blocked_reasons`, concretely — the gate that refused, the input that was
  missing, the dependency that never completed.
- A blocked run is **never relabelled** — not as a pass, not as a known-flaky skip, not as an
  expected failure. If the swarm blocks on its own meta-task, that is the finding, and it is fixed
  or the milestone does not close.

## The gate rule (§8.4)

> **On success, this harness — seeded fresh from the live milestone's needs — is the FIRST
> acceptance gate for any future meta-refactor, and it is re-run at every milestone close, before
> merge.**

Concretely:

- Any change that refactors the swarm's own orchestration — planner, runner, scheduler, gates,
  Task Store, correlation plumbing — must pass this harness before its other acceptance evidence is
  even read. It is the first gate, not an additional one.
- It runs at **every milestone close**, before the closing merge, whether or not the milestone
  touched orchestration code. A milestone that cannot drive its own needs through the swarm does
  not close.
- The brief at milestone close is **seeded fresh from the live milestone's needs** — what the
  milestone actually still requires — not replayed from a canned brief that was known to pass. A
  stale seed proves the harness can repeat itself; a fresh seed proves it can do the current work.
- A harness failure at milestone close blocks the merge until the failure is fixed and the harness
  passes, or the failure is adjudicated as a genuine `BLOCKED` with concrete reasons and the
  milestone scope is changed accordingly. It is never merged around.

## Running it at milestone close

1. Write the brief from the milestone's live needs: the remaining, unmet requirements of the
   milestone, stated as a brief — not a summary of work already done.
2. Run the harness with that brief:

   ```bash
   python3 scripts/swarm_selfhost.py --brief "<live milestone needs>" --pattern feature --json
   ```

   Add `--out PATH` to keep the evidence record with the milestone-close artifacts.
3. Check the exit code first: `0` is the only pass.
4. Read the evidence: confirm every entry in `tasks` is `DONE`, `correlation_ids_seen` contains
   exactly the run's `correlation_id`, and `blocked_reasons` is empty.
5. Only then proceed to the milestone's remaining gates and the closing merge. If the harness
   failed, stop: read `blocked_reasons`, fix the cause or re-scope the milestone, and re-run.

## Honest limits

A harness pass is strong evidence about plumbing and no evidence about model quality. Plainly:

- **Dry-run results are canned.** `swarm_run --dry-run` dispatches canned agent results instead of
  live model sessions. The harness therefore proves the **orchestration, gates, and correlation
  plumbing**: that a brief is planned into a correct DAG, that the scheduler dispatches and applies
  results in dependency order, that gates execute and their signed verdicts bind, that correlation
  ids survive every hop, and that the Task Store lineage completes. It does **not** prove that a
  live agent would produce good work on the meta-task, and a pass must never be quoted as evidence
  of output quality.
- **The omp SCORING stack (Phase 3) is not exercised here.** Scoring of live agent sessions happens
  in real omp sessions; the headless dry-run path contains no live session to score. Harness
  evidence and scoring evidence are separate records, and neither substitutes for the other.
- **A throwaway-key verdict is machinery evidence only.** It shows the gate scripts run and their
  verdicts are signed, applied, and obeyed. It says nothing about whether the gates' findings on
  real code are correct; that remains the gates' own acceptance.
- **One pattern, one brief per run.** A pass covers the brief and pattern run. Milestone-close
  seeding (fresh brief, `feature` pattern) is what makes that coverage meaningful over time; a
  library of historic passes on stale briefs is not a substitute for the next run.

The gate rule stands despite these limits, because the claim the harness backs is deliberately
narrow and load-bearing: *the swarm can take a real brief — including one about itself — and drive
it through its own planner, runner, gates, and records to completion, under one correlation id,
with no step exempted.* That, and only that, is what a pass asserts.
