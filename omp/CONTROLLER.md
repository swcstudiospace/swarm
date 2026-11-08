# Controller source and structured payload contract

## Source checkout versus Task Store

`swarm_gate` accepts `source_root` and `expected_head` together. Omit both to
retain the existing behavior. `source_root` is an absolute git worktree root in
the **same git repository as the gate session's actual cwd**. `expected_head`
is the full lowercase commit object id (40 or 64 hex characters), not a branch,
short SHA or `HEAD` expression.

The extension still sends `--root=<git toplevel of ctx.cwd>`. Its bridge still
selects state using the existing trusted `SWARM_DIR`, or the cwd repository's
`.swarm` when that override is absent. No tool parameter selects a Task Store,
signer, caller, gate owner or target. Python requires an **existing** `tasks.db`
and a running canonical gate task with the supplied correlation and nonempty
targets before scanning. It pins that state directory while changing only the
scan root. A source-local `.swarm` never replaces the selected store.

The source must have exactly the reviewed HEAD and no staged, unstaged or
untracked nonignored inputs, both before scanning and immediately before verdict
issuance. Runner caches/artifacts must already be ignored or kept outside the
source tree; the gate does not edit ignore rules. A stale/dirty tree fails with
`E-CONTRACT`, an unrelated repository or unavailable canonical store fails
closed, and a source-bound dry run is refused. Signing, session-advisory behavior,
lease/correlation checks and gate ownership are unchanged. The native gate
routes do not claim these new Python-only source flags; use the canonical Python
gate engine for this contract.

Each issued file envelope and per-target signed row includes
`payload.source_binding`:

- `owner_root`: the gate session's repository root, used to prove worktree membership;
- `source_root`: the real source worktree root actually scanned;
- `expected_head`: the exact reviewed source commit, checked before and after scanning;
- `task_store`: the real existing canonical `tasks.db` path.

A trusted controller may retain a Task Store owned by another repository via
`SWARM_DIR`. For example, to gate AgentSwarm while preserving a PumpGrok task:

1. The trusted fresh gate session has actual cwd in the AgentSwarm checkout,
   and `SWARM_DIR` remains the existing canonical PumpGrok `.swarm`.
2. Call `swarm_gate` as the assigned gate owner, with its real task/correlation,
   `source_root` naming the reviewed clean AgentSwarm worktree and `expected_head`
   naming that worktree's final reviewed commit.
3. Inspect the new signed artifact and canonical target rows, including
   `source_binding`, findings, task/correlation, signature validity, recorded
   targets and current lease. An advisory envelope or empty `recorded` list is
   not a recorded signed gate.

One invocation certifies one source checkout. A gate whose `gate_for` mixes
AgentSwarm and PumpGrok cannot honestly certify both with one source root.
Schedule source-specific gate tasks through the canonical planner; do not
rewrite old verdicts, reset history, reuse a prior PASS or fabricate coverage.

## Lossless structured data

Some hosts project objects to their schema's declared properties and erase
opaque result/registry objects or dynamically keyed finding maps to `{}`.
Use these published JSON-text encodings on those hosts:

| Tool | Lossless parameter | Parsed value |
| --- | --- | --- |
| `swarm_ingest` | `result_json` | complete task.result object, including nested metadata |
| `swarm_gate` | `per_target_findings_json` | `{target task id: [canonical finding objects]}` |
| `swarm_tool_call` | `input_json` | complete registry input object, including nested arrays/objects |

Supply the JSON text directly as the string value (normal JSON transport escaping
only). Omit the corresponding object field entirely. The object forms `result`,
`per_target_findings` and `input` remain supported on hosts that preserve objects.
Two encodings of the same payload, malformed JSON, arrays, scalars and null at
the object boundary are refused before any bridge call/input file write.
The parsed object is serialized without projection: ingestion and findings still
use bridge-owned files, and registry calls still use their existing bounded JSON
argv. Python retains all existing result, finding, registry schema and authority
validation; JSON text is not raw argv, a model-controlled file path, a caller
identity override or a verdict/approval field. Release gates still refuse
per-target findings.

## Activation and integrator checks

This patch does not modify installed/global extension configuration or restart
services. `SWARM_ROOT` only chooses Python scripts. Changing it **cannot** reload
an already imported TypeScript extension or repair the current session schema.
A child created from the same already loaded host is not evidence of fresh code.

The documented installation loads an `omp/` package through an extension entry
at session start (`README.md`, installation section). The existing headless
runner builds a fresh process with `-e <runtime>/omp --cwd <repo>`
(`scripts/swarm_run.py`, `invocation`); this is an implemented CLI launch shape,
not authorization to launch it from a specialist. A corrected-source launch must
load the intended extension once (not alongside a stale second registration),
use the matching corrected Python runtime, preserve the configured signer and
canonical state, and have the correct real cwd. Inspect that new session's actual
schema for all three JSON-text fields and `source_root`/`expected_head` first.

The current AgentSwarm guard rejects nested `omp` CLI calls and all direct
shell gate-script invocations (`omp/src/guard.ts`, `nested-agent` and
`gate-script-shell`). The task surface has no cwd/reload operation. Therefore,
inside an already running guarded session there is no demonstrated supported
reload/launch operation for this repair. The operator/trusted launcher must
supply the fresh guarded process with the intended extension/cwd configuration.
Do not work around a denial with another tool, a copied launcher, disabled
guards, raw protected writes, or signer/config changes. A mock bridge echo is
not activation or gate evidence.

After both implementation lanes have joined, the integrator should run once:

- The existing `omp/package.json` test script (extension tests in their separate
  process, then remaining tests), including `structured_payload.test.ts` and
  `source_binding.int.test.ts`. The integration fixtures run real Python gates,
  a real pytest runner and real signature verification against temporary stores.
- Existing Python script/verdict and engine-route contract suites affected by
  `qa_gate`, `rev_gate`, `sec_gate`, `rel_plan`, `Ctx` and `issue_gate`.
- A fresh correctly activated gate session against each actual reviewed source,
  preserving the canonical existing Task Store and signing configuration. Verify
  the genuine signed artifact and source-specific recorded rows, not just tool
  schema/argv, and retain the task/correlation audit history.

No build, test, lint, format, real gate or commit was run by this patch producer.
These are pending integrator checks, not reported passes.
