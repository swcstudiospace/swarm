# OMP plugin and local MCP integration — observed behaviour (Wave 1)

This document describes only what is on disk today: the `/swarm-status`
command in `omp/src/swarm_status.ts`, the local stdio MCP server in
`scripts/swarm_mcp.py`, and their shared read route
`scripts/orch_status.py`. Every claim below cites the file it was observed
in. Anything not built yet is named as absent, not described as available.

## Version

- The MCP server reports `{"name": "agent-swarm", "version": "0.1.0"}`
  (`scripts/swarm_mcp.py`, `SERVER_INFO`).
- The omp extension package on disk declares `"version": "0.1.0"`
  (`omp/package.json`).

## `/swarm-status` command (`omp/src/swarm_status.ts`)

Registration: the extension factory registers the command as
`swarm-status` with `swarmStatusCommand(scoped)`
(`omp/src/index.ts`, registration comment: "a read-only view of one
correlation through orch_status (no writes, no model turn)").

Observed behaviour of the handler (`omp/src/swarm_status.ts`):

- It takes exactly one argument: a correlation id. Surrounding whitespace
  is trimmed; an empty argument or any embedded whitespace returns the
  usage string (`SWARM_STATUS_USAGE` in `omp/src/swarm_status.ts`)
  and never reaches the bridge.
- A correlation id that does not match `ID_PATTERN` (imported from
  `omp/src/tools.ts` into `omp/src/swarm_status.ts`) is refused with an
  "invalid correlation id" message, also without reaching the bridge.
- On a valid id it makes exactly one bridge call to script `orch_status`
  with the parsed correlation id, in the session cwd.
- It never falls back to the latest correlation, writes nothing, and
  starts no model turn (no `sendUserMessage`, no provider call).
  (Module header of `omp/src/swarm_status.ts`.)
- A bridge throw is shown as an error with the thrown message; a
  non-zero `orch_status` exit is shown as an error naming the exit
  code and the backend detail (error message, else summary, else the
  whole JSON). (`omp/src/swarm_status.ts`, handler body.)
- On success it shows the backend `summary` string, or the whole JSON
  if there is no summary string.
- Display: with a UI it uses `ctx.ui.notify` at info/warning/error
  level; without one (headless/rpc) it writes to stderr prefixed
  `[/swarm-status]`, never stdout. (`show()` in
  `omp/src/swarm_status.ts`.)

## `/swarm-health` and `/swarm-results` commands (`omp/src/swarm_status.ts`, 2026-12-13)

- `/swarm-health` takes no argument (any non-whitespace argument is a usage
  error and never reaches the bridge). It makes one bridge call,
  `orch_status --json` (latest correlation), and on exit 0 shows
  `health: ok` plus the backend summary; a bridge throw or non-zero exit is
  shown as an error with the backend detail. (`swarmHealthCommand`,
  `parseSwarmHealthArgs`.)
- `/swarm-results <correlation-id>` parses exactly like `/swarm-status`
  (one id, `ID_PATTERN`, never falls back to latest) and renders the task
  rows compactly (`task_id state outputs=<n>` lines) when the payload
  carries a `tasks` array, else the summary/whole JSON.
  (`swarmResultsCommand`, `parseSwarmResultsArgs`.)
- Both are registered beside `swarm-status` on the same scoped bridge in
  `omp/src/index.ts`.

## MCP stdio adapter (`scripts/swarm_mcp.py`)

- Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout, one
  object per line, diagnostics on stderr only, standard library only.
  Requests are answered synchronously in arrival order; the module
  header states cancellations are accepted and ignored here.
  (`scripts/swarm_mcp.py`, module docstring.)
- Protocol revisions offered: `2025-06-18` (structured tool output)
  and `2024-11-05` (text only). An unknown requested revision is
  answered with the first; a second `initialize` on one connection is
  an invalid-request error. (`PROTOCOL_VERSIONS`, `_initialize` in
  `scripts/swarm_mcp.py`.)
- The TypeScript entry `scripts/ts/swarm_mcp.ts` is a pass-through to
  the Python server; the protocol core stays in Python. (That file.)

### The `swarm_status` tool

- Three tools are exposed: `swarm_status` ("Task rows of one correlation
  from the Swarm task store, one page per call. Read-only."),
  `swarm_health` (no arguments; latest-correlation health as structured
  content — `correlation_id` is the backend's latest pointer and is null
  when no `.swarm/latest_correlation` pointer exists), and
  `swarm_results` (required `correlation_id`; same payload shape and
  paging as `swarm_status`). (`_tool_descriptors`, `_swarm_health`,
  `_swarm_results` in `scripts/swarm_mcp.py`.)
- Its input schema requires `correlation_id` (string; "Never falls
  back to another one"), accepts optional integer `limit` and string
  `cursor`, and sets `additionalProperties: false`.
  (`_tool_descriptor` in `scripts/swarm_mcp.py`.)
- `limit` must be an integer from 1 to `PAGE_SIZE` (50); the same
  value is the default. (`swarm/mcp_projection.py`, `PAGE_SIZE`.)
- Backend: each call runs `scripts/orch_status.py` as a child process
  with an explicit correlation id and `--json`, in the repo root, with
  stdin closed. Projection of the page is delegated to
  `swarm/mcp_projection.py`. (`_run_backend`, `_swarm_status` in
  `scripts/swarm_mcp.py`; import line there.)
- The module states it holds no projection, lifecycle or approval
  logic, never writes to the task store, and reads no signing material
  itself. (Module docstring of `scripts/swarm_mcp.py`. This does not
  cover the backend side effects in the next section.)

### Caps and child environment (`scripts/swarm_mcp.py`)

| Constant | Value | Observed effect |
|---|---|---|
| `MAX_LINE_BYTES` | 65536 | Content of one request line, excluding its newline. An oversized line is discarded without being held in memory and answered with an invalid-request error naming the cap. (`read_request`, `main`.) |
| `MAX_JSON_DEPTH` | 32 | A message nested past this depth gets an invalid-request error (a notification or a response gets no reply). Depth is counted iteratively. (`_json_depth`, `_refused_for_depth`.) |
| `BACKEND_STDOUT_MAX_BYTES` | 1048576 | Backend stdout is read to EOF under this cap; past it the backend process group is killed and a "wrote more than" reason is returned. (`_capture_stdout`, `_run_backend`.) |
| `BACKEND_TIMEOUT_S` | 10.0 | The backend child must finish within this deadline, else it is killed and a timeout reason is returned. (`_run_backend`.) |
| `SUMMARY_MAX_CHARS` | 512 | Diagnostics returned to a client are stripped of control characters and truncated to this length. (`_clean`.) |

- Child environment is an allowlist (`PATH`, `HOME`, `SWARM_DIR` when
  present) plus fixed `LANG`, `SWARM_PURE_PYTHON=1`, `PYTHONPATH` set
  to the repo root, and bytecode/unbuffered flags. Signing material is
  never copied. (`_child_env` in `scripts/swarm_mcp.py`.)
- Owner lifetime (AC-14.7-12): the backend runs in its own process group
  (`start_new_session=True`), is registered while active, and its whole
  group is SIGKILLed on stdin EOF, SIGTERM/SIGINT, timeout, or stdout
  overflow. Signal handlers write only to stderr/exit, never protocol
  stdout. (`scripts/swarm_mcp.py` `_spawn_backend`, `_stop_backend`,
  `_install_signal_handlers`; proofs in `tests/test_mcp_hardening_proofs.py`.)
- Diagnostics are stripped of control characters, redacted through
  `swarm.redact.redact_text`, and bounded by `SUMMARY_MAX_CHARS`; a
  summary containing `Traceback` is replaced by the sanitized exit-status
  message. (`_clean`, `_safe_summary` in `scripts/swarm_mcp.py`.)
- `--dry-run` prints a status record (agent `A01`, script `swarm_mcp`,
  protocol versions, server info) and exits 0 without reading stdin.
  (`main` in `scripts/swarm_mcp.py`.)
- Workspace registration on disk: `.mcp.json` carries an
  `agent-swarm` server entry whose command runs
  `scripts/swarm_mcp.py` with `python3`. (`.mcp.json`.)

## Read-only narrowing (AC-14.7-06 not met as written)

- Commit `b1d1e5ab6913ce8ecc07e052f2d3f2cea538f63b` ("fix(14.7): read
  routes create no store, key or SQLite sidecar (AC-14.7-06,
  narrowed)") records the narrowing: a read route may create
  `.swarm/`, `.swarm/.gitignore`, and append `.swarm/events.jsonl`;
  creating the task store, a signing key, or SQLite sidecars
  (`-shm`/`-wal`) stays forbidden, and read-route JSON output is
  unchanged. (Commit message of `b1d1e5a`; files changed there:
  `scripts/orch_status.py`, `swarm/handover.py`, `swarm/taskstore.py`,
  `tests/test_readonly_safety.py`.)
- AC-14.7-06 as written ("read-only, zero mutation") is therefore not
  met: "Criterion as written unmet. Narrowed by `b1d1e5a`."
  (`.planning/milestones/v2.4-phases/14.7-omp-plugin-and-local-mcp-integration/14.7-CONTRACT.md`,
  section (b), AC-06 row.)
- Consequence for the two surfaces above: "read-only" for
  `/swarm-status` and the MCP `swarm_status` tool means no task-store
  mutation by the surface itself; the shared `orch_status` backend may
  still produce the narrowed `.swarm/` side effects listed above.
  (`omp/src/swarm_status.ts` header; `scripts/swarm_mcp.py` docstring;
  commit `b1d1e5a`.)

## Wave 2 status (AC-14.7-07..16 partially implemented 2026-12-13)
- Terminology: "Wave 2" in the contract means the admission/runner plans
  W2-01..W2-04 (AC-14.7-07..16). The health/results surfaces added
  2026-12-13 are Wave-1 AC-14.7-02 completion, not Wave 2.
- Implemented 2026-12-13 (store/MCP layer): admission receipts with
  single-transaction dedupe (`TaskStore.admit`, AC-14.7-07), pre-admission
  validation caps (1MB payload / depth 32, AC-14.7-09), durable
  cancellation linearization (`request_cancel`, AC-14.7-11), generation
  fencing API (`claim_ownership`/`assert_generation`, AC-14.7-08 store
  layer), zero automatic MCP starts in child contexts (`SWARM_CHILD=1` /
  `SWARM_AGENT_SESSION` refuse exit 2, AC-14.7-13), health
  backend/native readiness fields (AC-14.7-16 status part), serial/parallel
  measurements artifact (AC-14.7-17, phase evidence).
- Added 2027-01-02 (14.7-03 gap closure): `TaskStore` optional ownership
  generation binding (`ownership_generation`, `bind_ownership`, env
  `SWARM_OWNERSHIP_GENERATION`) rejects stale task/verdict/artifact writes
  with `E_INPUT` inside the mutation transaction; `swarm_run` claims
  `runner:<pid>` ownership before dispatch and propagates the generation
  to scheduler/worker/gate-script stores while stripping it from agent
  sessions. The MCP server now kills its backend process group on owner
  shutdown, timeout and overflow and sanitizes/redacts diagnostics.
  Proofs: `tests/test_admission.py` and `tests/test_mcp_hardening_proofs.py`.
  Residuals accepted in the v2.4 audit debt appendix: host-only AC-01
  discovery/visibility observations, AC-06 narrowed read-route side effects,
  ambient-config child-exclusion proof for AC-13, and full authorization /
  budget matrix breadth for AC-14/AC-15.

- The phase contract records Wave 2 as four plans (14.7-W2-01 to
  14.7-W2-04), every one "NOT STARTED", and states "Wave 2 has no code
  in the repository". (`.planning/milestones/v2.4-phases/14.7-omp-plugin-and-local-mcp-integration/14.7-CONTRACT.md`,
  section (a).)
- Its section (b) lists AC-14.7-06 to AC-14.7-18 as unmet, including
  admission (07), root ownership and fencing (08), pre-admission
  validation (09), canonical runner dispatch (10), cancellation
  linearization (11), owner lifetime (12), zero automatic child starts
  (13), launch authority and gate checks (14), pumps/budgets (15), and
  status states/native readiness (16). (Same file, section (b).)
- Files the contract names for Wave 2 that are not on disk:
  `omp/src/control_commands.ts` and `omp/src/local_commands.ts` do not
  exist (checked in this checkout), and `scripts/ts/swarm_mcp.ts` is
  only the pass-through noted above, not a protocol implementation.
  (`.planning/milestones/v2.4-phases/14.7-omp-plugin-and-local-mcp-integration/14.7-CONTRACT.md`,
  section (a) file map; `scripts/ts/swarm_mcp.ts`.)

### Named deferrals

The user-accepted deferral table
(`.planning/milestones/v2.4-phases/14.7-omp-plugin-and-local-mcp-integration/evidence/w1-named-deferrals.md`)
states "An accepted deferral is not a passed AC" and names:

- AC-14.7-07 admission and receipt — needs 14.4 coordination.
- AC-14.7-08 root ownership and fencing — DA-05, DA-SEC-05/06.
- AC-14.7-10 runner dispatch — 14.4.
- AC-14.7-11 cancellation linearization — DA-06 mechanism open.
- AC-14.7-12 owner lifetime — DA-07, 14.4.
- AC-14.7-13 zero automatic MCP starts — DA-SEC-07; Wave 1 registers no config.
- AC-14.7-14 launch authority and gate delegation — DA-SEC-05/06/08.
- AC-14.7-15 pumps and budgets — DA-SEC-09.
- AC-14.7-17 measurement and AC-14.7-18 documentation — parent, after/at close.
- Also deferred: child MCP exclusion (DA-SEC-07).

All rows above are from
`.planning/milestones/v2.4-phases/14.7-omp-plugin-and-local-mcp-integration/evidence/w1-named-deferrals.md`.
AC-14.7-09 and AC-14.7-16 are unmet in the contract's section (b) but
have no row in that deferral table. (Same two files.)

## Evidence pointers

Phase folder:
`.planning/milestones/v2.4-phases/14.7-omp-plugin-and-local-mcp-integration/`

- `14.7-CONTRACT.md` — Wave 2 split, unmet AC-14.7-06..18 table.
- `14.7-VERIFICATION.md` — baseline verification the contract cites.
- `evidence/w1/RESULT.md` — Wave 1 Task 4 checkpoint transcripts
  summary (records AC-14.7-02/05 as NOT PASS at that checkpoint).
- `evidence/w1/ACCEPTANCE.md` — user acceptance of AC-14.7-02 and
  AC-14.7-05 with caveats; AC-14.7-01 still PARTIAL.
- `evidence/w1-named-deferrals.md` — deferral table quoted above.
- `evidence/w1-contract-decision.md` — Wave 1 contract decision record.

Test files present for these surfaces: `tests/test_mcp_protocol.py`,
`tests/test_dual_adapter_parity.py`, `tests/test_readonly_safety.py`,
`omp/test/swarm_status.test.ts`. (Presence on disk observed; no test
results are claimed here.)