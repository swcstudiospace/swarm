# Phase 8 intake gate (PSTACK U32 + U33 + U34)

Phase 8 adds a done-gate at result intake, a structured rework loop for the
failures it finds, and a strict separation between the worker's own pre-emit
check and the store-side gate. The gate lives in `swarm/intake_gate.py`
(`evaluate(result)`) and is wired into the one result path,
`swarm/results.py` `apply_result`, so the headless runner and
`orch_status.py --ingest` see exactly the same behaviour. Findings are built
with `swarm.gates.make_finding` and judged with the single shared verdict
rule, `swarm.gates.derive_verdict`: any finding at or above
`BLOCKING_SEVERITY` (`major`) fails. There is no second verdict rule for
intake.

## U32 — the done-gate at intake

A result cannot enter the DONE path unless it is first accepted as
`IN_REVIEW`, and for code results that acceptance is now conditional. The
gate is computed purely from the submitted result, before the `IN_REVIEW`
transition, and it bites **only when an output kind is code**: at least one
entry of `outputs[]` has `kind` in `CODE_KINDS = {"code.patch"}`. When it
bites, all three checks must pass:

| # | Check | Finding kind on failure | Severity |
| --- | --- | --- | --- |
| a | At least one output carries a non-empty `digest` — an artifact/digest reference, not prose. A claim in `summary_md`, or a `uri` with an empty digest, does not count. | `intake-missing-artifact-digest` | major |
| b | Test evidence is present and judged on behaviour: `evidence.tests.exit_code` is `0`, `passed` is at least 1, and `failed` is `0`. Absent or malformed test evidence is `intake-missing-test-evidence`; evidence that is present but reports a non-zero exit, no passes, or any failures is `intake-test-evidence-failed`. "Tests pass" written in prose is not evidence. | `intake-missing-test-evidence` or `intake-test-evidence-failed` | major |
| c | A deslop pass is recorded: `evidence.deslop.performed` is exactly `True` (not a truthy string, not a prose claim). | `intake-missing-deslop` | major |

Every intake finding is `major`, so under `derive_verdict` any single
finding fails the verdict. A failing result is **not** recorded as
`IN_REVIEW` and its outputs/artifacts are **not** recorded; it is rejected
at intake and returned as rework (U33 below). Passing intake is necessary,
not sufficient: the task still reaches `DONE` only through the normal
reconcile path (`IN_REVIEW` → `APPROVED` → `DONE` with its required gates).

### The frozen evidence contract

The shape of `result.evidence` is frozen for this gate. Field names and
types do not change without a contract change:

```json
{
  "task_id": "T-…",
  "state": "IN_REVIEW",
  "outputs": [
    {"kind": "code.patch", "uri": "file://…", "version": "1", "digest": "sha256:…"}
  ],
  "evidence": {
    "tests": {"command": "python3 -m pytest tests/test_x.py -q", "exit_code": 0, "passed": 12, "failed": 0},
    "deslop": {"performed": true, "tool": "…"}
  }
}
```

`evidence.tests` carries `command`, `exit_code`, `passed` and `failed`;
`evidence.deslop` carries `performed` and `tool`. The gate reads the
recorded values — the test command's exit code and pass/fail counts, and
the deslop flag — never a narrative summary of them.

## U33 — the rework loop

An intake failure is not a dead end and not a silent rejection. In one
store transaction, `apply_result`:

1. appends the findings to the task as structured feedback (the store's
   feedback record, the same channel gate feedback uses), so the worker
   reworks against named finding kinds, not a free-text complaint;
2. updates `notes.intake_failures`, a map from failure signature to count.
   The signature is the sha256 hex of the sorted finding kinds, so the
   same set of failures always produces the same signature;
3. moves the task to `CHANGES_REQUESTED` with reason
   `intake gate failed: <kinds>`.

From `CHANGES_REQUESTED` the task returns to work and the worker submits a
fresh `IN_REVIEW` result, which the gate evaluates again from scratch.
Each loop is recorded: the feedback entries, the per-signature count in
`notes.intake_failures`, and the transition history together are the
attempt history of the loop.

The escalation threshold is **3 identical failures, and it is locked
here**: when one signature's count reaches `ESCALATE_AFTER = 3`, the task
moves `CHANGES_REQUESTED` → `ESCALATED` with reason
`intake gate: identical failure x3`, and intake emits
`escalation.request` with `{task_id, signature, finding kinds}` for A01 /
a human to decide. The count is per signature — three *different*
failures do not add up to an escalation under this rule; only the same
failure, submitted three times, does.

## U34 — separation of self-verify and the intake gate

There are two checks, they run in different places, and they must not be
merged:

|  | Worker's self-verify | Intake gate |
| --- | --- | --- |
| What | The `swarm-self-verify` skill (`prompts/skills/shared/self-verify.md`): criteria, artifacts, findings, contract, secrets | `swarm/intake_gate.py` `evaluate`, called by `swarm/results.py` `apply_result` |
| Where | In the worker, before it emits its `task.result` | Store-side, when the result is applied, independent of the worker |
| Force | Advisory: it tells the worker to fix its draft or pick an honest state before submitting | Binding: a failing verdict rejects the result at intake (U32/U33) |

A `self_verified` claim in a result **never** substitutes for evidence and
never satisfies checks (a)–(c). The gate does not read the claim; it reads
the digest, the test numbers and the deslop flag in the result itself.
Keeping the two checks separate is the point of U34: the worker's
checklist can mirror the gate's checks to catch problems early, but the
producer never grades its own homework — the store-side gate re-derives
the verdict from the evidence, every time.

## Scope limits

Stated plainly, the gate does **not** apply to:

- **Non-code results.** If no output kind is in `CODE_KINDS`,
  `evaluate` returns no findings. Documentation, design and other
  non-`code.patch` results are not evidence-gated.
- **Gate tasks.** A task with `notes.gate` set keeps its existing D-12
  gate path: only verdict rows recorded by the gate scripts satisfy a
  gate, and the agent's `verdicts{}` remain advisory feedback. The intake
  gate is skipped for them, as are `BLOCKED` and `FAILED` results and
  `IN_PROGRESS` heartbeats.
- **Canned dry-run results.** Dry-run outputs (kind `capability`) carry
  no `code.patch` output, so they pass through unaffected, exactly as
  before Phase 8.
