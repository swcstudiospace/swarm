# Operations runbook

Commands assume the repo root. The registry command is `python3 -m swarm.tool_registry`. Docs and contract tests are generated; do not hand-edit `docs/tools/` or `tests/generated/test_tool_contracts.py`.

CI (`.github/workflows/ci.yml`) runs `check`, `docs --check`, and `gen-tests --check` on every push and pull request. `.pre-commit-config.yaml` runs the same three checks before a commit when the hook is installed. Both checks are read-only: drift fails instead of silently regenerating files. CI remains the enforced branch gate.

## Enable the commit-time drift gate

Install the optional `pre-commit` development tool, then run:

```bash
pre-commit install
pre-commit run --all-files
```

The hooks use the existing `python3` runtime, pass no filenames, and run even when the staged files are unrelated to the registry. At commit time, pre-commit temporarily stashes unstaged changes, so the checks see the staged snapshot. If a hook fails, regenerate the docs and contract tests using the commands below, stage the generated files with the registry change, and retry.

Without pre-commit, run `python3 -m swarm.tool_registry check`, `docs --check`, and `gen-tests --check` locally before pushing. The swarm runtime does not depend on pre-commit, and the existing CI checks remain active.

## Validate the omp shell guard

From `omp/`, run `bun run test`, not a bare full `bun test`: the extension registration test mocks `node:fs` and runs in its own process.

The raw shell scanners retain literal spans by index, and plain unquoted words are reused instead of rebuilt character by character. Quote, escape, comment, heredoc and operator handling is unchanged. The WR-09 regression still checks the original million-byte inputs, the 40× differential cap, and the 3× cap for doubling the same input shape from 400 KB to 800 KB.

## Private signer bootstrap

Use an existing operator-provisioned signer; never print it or paste it into an agent prompt.
The trusted signer accepts `SWARM_ED25519_KEY_FILE`, or the conventional
`${XDG_CONFIG_HOME:-$HOME/.config}/agent-swarm/signing-key.hex` when raw signing variables are unset.
The file must be owned by the controller user, have no group/world permissions, and contain
exactly a 64-hex Ed25519 seed with an optional final newline. Symlink components, nonregular
files, unsafe modes, changed-during-read metadata, and invalid contents fail closed with redacted
errors. The conventional containing directory must also be owner-only.

```bash
export SWARM_ED25519_KEY_FILE="$HOME/.config/agent-swarm/signing-key.hex"
export SWARM_REQUIRE_KEY=1
python3 -c 'from swarm.envelope import real_key_configured, signing_config_error; print({"ready": real_key_configured(), "error": signing_config_error()})'
```

The probe reports readiness only; it does not emit key material. Canonical live/reused planning
signs and verifies the persisted-plan execution assignment before `/swarm` dispatches A01.
Dry-run/keyless/advisory planning is not authenticated execution. Specialist environments omit
raw signing variables and loadable private references, and agent-session flags disable discovery.
OMP receives separate `SWARM_SIGNER_DENY_PATHS` metadata so its guard also protects custom
controller key locations. This deny-only policy cannot load a signer, grants no authority,
and is excluded from prompts, argv, and dry-run diagnostics.

After leasing a specialist task `IN_PROGRESS`, A01 obtains its exact canonical prompt with
`swarm_assignment({task_id, correlation_id})`. The fixed `orch_assign` operation verifies
the persisted task/correlation/manifest target and real signature without changing state,
attempts, history, or logs. Only A01 can call it; no arbitrary code, envelope, agent, payload,
key, or path is accepted. Pass the verified prompt unchanged to the specialist.
Missing, unleased, child/advisory, mismatched, and dry-run requests fail closed.
Generic code-execution devices remain forbidden; this operation is not an eval exception.

## Intended A01 amendment operation

`swarm_amend` is a fixed A01-only source grant (`SWARM_TOOLS` / `ORCH_SWARM_TOOLS` in
`scripts/build_agents.py`). Specialists and gate agents are denied it. It is backed by
`scripts/orch_amend.py` and the TypeScript passthrough `scripts/ts/orch_amend.ts`. Parameters
are `correlation_id`, `reason`, and `changes[]`. Each change requires `task_id`, `pin_inputs[]`,
`add_dependencies[]`, and `add_acceptance[]`. Arrays may be empty, but the batch must change
something. `pin_inputs` objects are `kind`, `uri`, `version`, and `digest` (`sha256:` plus 64 hex
digits). There is no caller-supplied signature, envelope, SQL, code, root path, or mutation of
risk, budget, agent, capability, state, or gates.

The intended effect is limited to unleased `PLANNED`, `BLOCKED`, and `RETRY` tasks in the exact
correlation. Dependencies and acceptance criteria are append-only. The whole post-amend graph is
checked for cycles before any write, and one TaskStore transaction applies the batch or none.
Original task id, state, attempt, agent, capability, risk, budget, gates, and outputs stay put.
DONE is not reopened.

This section states the source contract only. Generated role files are not hand-edited. Parent
regeneration (`python3 scripts/build_agents.py`) is what adds the tool name to the A01 omp agent.
A running host does not load that grant until its supported process start. Do not describe the
operation as mounted or smoke-verified from these source edits alone.

Use normal OMP `write` approvals or `--omp-approval-mode always-ask`; do not substitute a bypass.
Grok's unsupported headless transport is rejected before claims. The lexical shell guard protects
deterministically resolved signer reads, but is not an OS sandbox for opaque code or symlink aliases.
Run only trusted controller code and preserve normal approvals. Restart the OMP process to load
updated extension code; changing a separate shell cannot refresh an already-running host.


## Add a lane tool

1. Pick the owner agent and the prefix from the manifest (`orch_`, `req_`, `arch_`, `ux_`, `be_`, `fe_`, `data_`, `qa_`, `rev_`, `sec_`, `devops_`, `rel_`, `obs_`, `maint_`, `docs_`). The name must be unique.
2. Add a handler `call`-style function under `swarm/tools/`. The registry imports it only through `call`.
3. Append a `swarm.tool.v1` object to that agent's `registered_tools` in `agents.json`: purpose, input and output schemas, the five error states, `timeout_s`, idempotency, `permitted_callers`, `entrypoint`, `handler`, and examples for success, invalid input, an unauthorized caller, dependency, timeout, and partial success.
4. `python3 -m swarm.tool_registry check`
5. `python3 -m swarm.tool_registry docs` and `python3 -m swarm.tool_registry gen-tests`
6. `python3 -m pytest -o addopts='' tests/generated/test_tool_contracts.py tests/test_lane_tools.py`

Counts below 8 are normal. Do not invent tools to fill the table. Write the reason in the phase dedup notes.

## Add a shared tool

Same contract, with three differences:

- `owner` is `shared` and the name starts with `shared_`.
- The object goes in top-level `shared_tools`, not on an agent.
- `permitted_callers` lists at least two agent ids that already perform this operation. A one-caller helper stays a lane tool.

Then regenerate docs and contract tests the same way. The catalog groups the new row under `### shared` and under each permitted agent.

## Change ACP permissions

Permissions are the manifest, not a second file.

- To allow a message, add the type to the sender's `produces` and the recipient's `consumes`. Both sides are required. Removing either side denies the message.
- To allow a tool, add the agent id to that tool's `permitted_callers`.
- `python3 -m swarm.tool_registry check` after the edit. `routing_table()` in `swarm/acp.py` picks up the new rows on the next process start. There is no peer list to update.

A denied message or tool returns `UNAUTHORIZED` and an audit entry `{caller, target, reason}`.

## Diagnose a dead or timing-out peer

1. Read the bus record `state`, `attempts`, `reason`, and `history`.
2. `DEAD_LETTERED` means the retry budget ran out. Open `Bus.dead` and read the stored envelope. The payload is intact. Compare `correlation_id` with the sender's log.
3. `reason: circuit open` means this peer already failed `breaker_threshold` times. Later calls do not wait for `timeout_hint_s`. Fix or restart the peer handler, then construct a new `Bus` (the breaker is in-memory).
4. Confirm the sender's own tool still works: `python3 -m swarm.tool_registry call --name <lane tool> --caller <agent> --input '<json>'`. A local SUCCESS next to a dead peer is expected.
5. `INVALID_INPUT` and `UNAUTHORIZED` are not peer health. Fix the envelope or the matrix. They do not move the breaker.

## Delivery states

| State | Operator action |
| --- | --- |
| `RESPONDED` | None. Match `correlation_id` to the request. |
| `INVALID_INPUT` | Read `errors` or `reason`. Fix the sender. Do not retry by hand more than once; the bus will not. |
| `UNAUTHORIZED` | Read the audit reason. Change `produces` / `consumes` or `permitted_callers` if the call should be legal. |
| `TIMED_OUT` | Intermediate. The bus already schedules the next attempt. |
| `FAILED` | Peer missing, handler crash, or circuit open. Read `reason`. |
| `DEAD_LETTERED` | Retry budget finished. Replay only after the peer is healthy, using the retained envelope. |

## Regenerate docs

```bash
python3 -m swarm.tool_registry check
python3 -m swarm.tool_registry docs
python3 -m swarm.tool_registry gen-tests
python3 -m swarm.tool_registry docs --check
python3 -m swarm.tool_registry gen-tests --check
```

`--check` exits 1 and prints the drifted paths. Commit the regenerated catalog, agent pages, and contract tests together. The pages always contain identity, handoffs, lane tools, shared tools, the ACP profile, and degradation. Empty lanes say so in a sentence; they do not use placeholder headings.
