# Program N3 — Phase 1 deterministic engagement (SPE-42218)

Ref: https://linear.app/swcstudio/issue/SPE-42218/phase-1-deterministic-engagement
Date: 2026-12-01 · Planning graph `ut-2176909abe` · Wave 2, node n3 (A05 BE)
Contract: one new doc, no code edits, no tracker writes; gates/formatters/tests skipped by
assignment. This node designs only; implementation is for the new milestone after v2.4 (§1 R1).

Target reads (the only repo evidence for “verified” below):
`docs/design/program-n1-SPE42215.md`, `omp/src/hooks.ts`, `omp/src/index.ts`,
`hooks/user_prompt_submit.py`, `tests/fixtures/classifier_prompts.json`. Every statement not
evidenced by those reads is a **design decision** (§2, labelled D) or **unknown** (§8), never
repo fact.

## 0. Story and acceptance criteria

- **US-42218-1** — As an operator I want SDLC engagement to be deterministic, observable, and
  escapable, so the same prompt always takes the same route and every route leaves a record.
- **AC-42218-1 (event)** — Given a top-level prompt reaches `before_agent_start` (omp) or
  `UserPromptSubmit` (Python hook) When the engagement decision is made Then exactly one
  `swarm.engagement.v1` JSONL event (§3) is attempted via the bridge to `.swarm/events.jsonl`,
  carrying `decision`, a `reason` from the 6-value enum, `prompt_hash`, `pattern`, and `ts`,
  and never the raw prompt.
- **AC-42218-2 (parity)** — Given the fixture corpus `tests/fixtures/classifier_prompts.json`
  When both classifier copies run it Then TS and Python agree on `decision`/`reason`/`pattern`
  for every case, including the 7 new pinned cases (§5.3: one per reason, plus one uplift
  `ORIGINAL` case).
- **AC-42218-3 (routing)** — Given a classified SDLC prompt When its deterministic scope
  estimate is above the 50-line / 3-file default Then the hard route applies (§6.2, exact
  `SWARM_CONTEXT` batch task shape); at or below, the soft route applies (§6.3). Given
  `SWARM_DISABLED=1` Then nothing is registered and no event is emitted.
- **AC-42218-4 (fail-open + preflight)** — Given the classifier or the event sink throws When
  a prompt is handled Then the prompt is left untouched (no block, no injected context), the
  failure is logged, and routing continues. Given A01's preflight depth probe fails Then A01
  returns `BLOCKED` with `needs: depth` **before** any `swarm_plan` call (§7).
- **AC-42218-5 (non-goals preserved)** — `GSD_HANDOFF` ownership and text are unchanged;
  GSD still owns the milestone loop, swarm owns parallel implementation lanes
  (`omp/src/hooks.ts:38-46`, §6.4).

## 1. Settled rulings (do not relitigate)

Rulings supplied with the assignment or inherited from N1 §1; decisions, not repo findings.

| # | Ruling | Repo corroboration in target reads |
|---|---|---|
| R1 | Program executes as a **new milestone after v2.4**; this graph is design docs only. | N1 §1 R1 (unknown as repo fact; stands on user authority). |
| R2 | **Hard-route default: 50 lines / 3 files.** Strictly above either bound hard-routes; at or below soft-routes. | N1 §1 R3 (unknown in repo; program default from N1 forward). Threshold semantics pinned in §6.1. |
| R3 | **Correlation draft**: milestone work is planned under a drafted correlation before any dispatch; A01's preflight (§7) runs inside that draft, before `swarm_plan`. | N1 §1 R4. |
| R4 | `SWARM_DISABLED=1` registers nothing — existing behaviour, preserved exactly. | Verified: `omp/src/index.ts:33-35` (factory returns before any registration); Python mirror at `hooks/user_prompt_submit.py:87-89`. |
| R5 | Engagement is **fail-OPEN and evented**: classifier/bridge/sink failure never blocks or rewrites the operator's prompt; the failure is logged and, where a decision exists, evented. | Fail-open verified: `omp/src/index.ts:77-84` (try/catch → `undefined`), `omp/src/hooks.ts:160-176`, `hooks/user_prompt_submit.py:99-102` (`{}` + stderr). Eventing is new design (§3). |
| R6 | `GSD_HANDOFF` ownership unchanged: `/gsd-autonomous` is GSD's milestone loop, not a swarm route and not a refusal. | Verified: `omp/src/hooks.ts:37-46,166-169`; classifier comment `hooks.ts:48`. |
| R7 | Classifier parity is pinned by the shared fixture corpus in both copies; no LLM, no learned model, no second classifier is introduced in Phase 1. | Parity verified today: `omp/src/hooks.ts:13-22,49-56` mirrors `hooks/user_prompt_submit.py:14-30,54-76` (incl. `re.ASCII` note, py:23-24); corpus at `tests/fixtures/classifier_prompts.json:1-41` (15 positive / 20 negative). |
| R8 | Rust-first read-only routing (N1 R2) is out of scope for this node; nothing here changes engine selection. Writes keep never-run-twice semantics, which the event write inherits (§3.4). | N1 §1 R2, §2 C6. |

## 2. Current state (verified) and the gap this phase closes

| Fact | Evidence |
|---|---|
| TS classifier returns a bare boolean: empty/slash/`<system-reminder` → false; `DISPATCH_MARKER`/`NEGATIVE` → false; trailing `?`/`QUESTION`/`TRIVIAL` → false; else `SDLC` test. | `omp/src/hooks.ts:49-56`; constants `hooks.ts:14-22`. |
| TS classifies the uplift `<ORIGINAL>`, not the wrapper, via `classifiedText` (one forward scan, `&amp;` decoded last). | `omp/src/hooks.ts:58-119,148-165`. |
| `swarmContext` suppresses swarm-slug/restricted sessions, `SWARM_CHILD=1`/`SWARM_AGENT`, and repeats (`SWARM_CONTEXT` already present); `/gsd-autonomous` gets `GSD_HANDOFF` instead. | `omp/src/hooks.ts:148-178`. |
| `SWARM_CONTEXT` already prescribes the exact batch task shape: one `task` call, non-empty `context` = the request, one task `{agent: "a01-orchestrator", task: <same request>, solutionSpace: <one-sentence goal>}`; a signed `/swarm` envelope, if present, is passed unchanged as task text with a non-empty summary `context`. | `omp/src/hooks.ts:24-35` (esp. 30-33). |
| Python `classify()` delegates to `swarm.signal_detector` when importable, else falls back to the mirrored inline logic, fail-open with a stderr note. Python has **no** `<ORIGINAL>` extraction: a wrapped uplift prompt is silent in the fallback. | `hooks/user_prompt_submit.py:54-76,16-18`. **This is the one known parity gap; §5 closes it.** |
| Python skips on `SWARM_DISABLED=1` (py:87-89) and `SWARM_CHILD=1` (py:90-92), injects `additionalContext` only, never kicks off a runner itself. | `hooks/user_prompt_submit.py:78-102`. |
| The omp factory registers tools/commands/hooks/guard/bar only; no fs, spawns, or `pi` action calls at registration (TOOL-01). Handlers may act. | `omp/src/index.ts:1-6,31-124`. The extension therefore **cannot dispatch `task` itself**; §6's “constructing the batch shape” means constructing the instruction payload, exactly as today. |
| No engagement decision is currently recorded anywhere in the target reads. | Gap: no event type, hash, or reason exists in `hooks.ts`/`index.ts`/`user_prompt_submit.py`. §3 is new design (D), not a description of existing code. |

## 3. Event schema — `swarm.engagement.v1` (D)

### 3.1 One event per handled prompt, one JSON object per line

Appended as a single line to `<runtime-root>/.swarm/events.jsonl`. Core fields (all required
unless marked optional; no other field may carry prompt-derived text):

| Field | Type | Rule |
|---|---|---|
| `schema` | string | Constant `"swarm.engagement.v1"`. |
| `event` | string | Constant `"engagement.decision"`. |
| `ts` | string | UTC ISO-8601 with `Z`, second precision, from an injected clock (`new Date().toISOString()` in TS; `datetime.now(timezone.utc)` in Python). Both copies format identically. |
| `decision` | enum | `"engage_hard" \| "engage_soft" \| "pass" \| "gsd_handoff"` (§4). |
| `reason` | enum | Exactly the 6 values of §4.2. |
| `prompt_hash` | string | `"sha256:"` + 64 lowercase hex of the UTF-8 bytes of the **classified text** (post-`<ORIGINAL>` extraction, §5.2), never of the raw wrapper. The raw prompt, and any substring of it beyond a closed-set pattern token (§3.2), never appears in the event. |
| `pattern` | string | Closed-set pattern id (§3.2); `"NONE"` when nothing matched. |
| `scope` | object (optional) | `{files: int, lines: int}` — the §6.1 deterministic estimate. Present iff `reason = "sdlc_match"`; absent otherwise (no invented sizing for non-SDLC prompts). |

Example (hard route; hash abbreviated in this doc only — stored events carry the full digest):

```json
{"schema":"swarm.engagement.v1","event":"engagement.decision","ts":"2026-12-01T00:00:00Z","decision":"engage_hard","reason":"sdlc_match","prompt_hash":"sha256:<64 hex>","pattern":"SDLC:implement","scope":{"files":4,"lines":0}}
```

### 3.2 `pattern` closed set

`pattern` names *which deterministic rule fired*, from a closed vocabulary — it is not a
prompt excerpt. SDLC verbs are the closed alternation already in the regexes
(`hooks.ts:21-22`, py:27-30), so echoing the matched verb leaks nothing the classifier
does not already publish:

- `SDLC:<verb>` — matched SDLC alternative, lowercased (e.g. `SDLC:implement`, `SDLC:write tests`).
- `QUESTION:<verb>` / `TRIVIAL:typo|TRIVIAL:rename` — the pre-empting rule.
- `NEGATIVE:<token>` — one of `/uplift`, `/think`, `explain only`, `/all-in-one:`; or `DISPATCH_MARKER`.
- `GSD_AUTONOMOUS`, `SESSION_SUPPRESSED`, `NONE`.

### 3.3 Emission points and ordering

1. TS: inside the existing `before_agent_start` handler (`omp/src/index.ts:77-84`), after
   `swarmContext`/`runtimeContext` decides — i.e. the structured wrapper of §5.1 returns
   `{decision, reason, pattern, scope}`, the handler appends the context exactly as today,
   then attempts the event. Event failure changes nothing already decided (R5).
2. Python: in `main()` (`user_prompt_submit.py:78-102`) at the same decision point, after
   `classify_engagement` (§5.1) and before printing `{}`/`additionalContext`.
3. Ordering within a session is append order; consumers must not assume clock monotonicity
   across the two surfaces. Each surface emits once per invocation it handles; if both
   surfaces ever handle the same prompt, they are two observations of one `prompt_hash` —
   consumers dedupe on `(prompt_hash, decision)`, the design claims no cross-surface
   exactly-once (§8).

### 3.4 Transport: via the bridge, single Python writer

- omp side: the event goes through the existing `Bridge` seam injected into
  `createSwarmExtension` (`omp/src/index.ts:25-29,40-45`) — a new bridge script request
  (name TBD by the implementing task, §8) whose Python side appends the one line. The TS
  extension writes no file itself, keeping TOOL-01 (`index.ts:3-5`) intact. Root resolution
  stays the bridge's existing job (N1 §2 C4: SWARM_ROOT → package realpath → E-DEP).
- Python-hook side: the hook is standalone by design (py:16-17 “must run without that
  import”), so it appends the same line directly when the runtime root is resolvable from
  its own path (it already self-locates via `Path(__file__).parent.parent`, py:12); when the
  root or file is not writable it drops the event and notes it on stderr — fail-open (R5).
- Never-run-twice: one attempt, no retry on either surface (a retried append could double-
  record; a lost event is acceptable, a duplicated or blocking one is not). No fsync or
  rotation is specified here; rotation is N1 NFR-42215-P1, owned by A01/A13, not this phase.

### 3.5 Fail-open contract (R5)

Classifier throw, bridge throw/timeout, and sink error are all swallowed at the handler
boundary that already exists (`index.ts:81-83`; py:99-102), logged via `HookLog.debug`
(`hooks.ts:127-142`) / stderr (py:65,100), and the prompt proceeds byte-identical. An
internal error that prevents any decision produces **no** engagement event (there is no
honest `reason` for it) — it is visible in the log sink only. This is the sole non-evented
path and tests pin it as such (T9, §9).

## 4. Decision and reason model (D)

### 4.1 Precedence (first match wins; mirrors today's guard order)

Evaluated on the classified text (§5.2), in this exact order — the same order
`swarmContext` + `classifyPrompt` already apply (`hooks.ts:155-176,49-56`), so Phase 1
changes no existing outcome, only names and records it:

| # | Condition (evidence for today's order) | `decision` | `reason` |
|---|---|---|---|
| 1 | Swarm-slug/restricted session, `SWARM_CHILD=1`, or `SWARM_AGENT` set (`hooks.ts:155-157`; py:90-92) | `pass` | `suppressed` |
| 2 | Classified text matches `^\s*/gsd-autonomous(\s\|$)` (`hooks.ts:166-169`) | `gsd_handoff` | `gsd_autonomous` |
| 3 | `SWARM_CONTEXT` already in the system prompt — repeat (`hooks.ts:170`) | `pass` | `suppressed` |
| 4 | Empty, leading `/`, or leading `<system-reminder` (`hooks.ts:52`; py:68) | `pass` | `suppressed` |
| 5 | `DISPATCH_MARKER` present, or any `NEGATIVE` token (`hooks.ts:53`; py:72-73) | `pass` | `opt_out_or_dispatch` |
| 6 | Trailing `?`, `QUESTION` prefix, or `TRIVIAL` match (`hooks.ts:54`; py:74) | `pass` | `question_or_trivial` |
| 7 | `SDLC` matches (`hooks.ts:55`; py:76) | `engage_hard` / `engage_soft` (§6) | `sdlc_match` |
| 8 | Fallthrough: no SDLC verb | `pass` | `no_sdlc_match` |

### 4.2 The 6-value `reason` enum (exhaustive)

`suppressed`, `gsd_autonomous`, `opt_out_or_dispatch`, `question_or_trivial`, `sdlc_match`,
`no_sdlc_match`. Every return path of both classifiers maps to exactly one value by §4.1;
there is no `other`/`unknown` value — an unmapped path is a bug the parity tests (§9) must
catch, not a runtime reason. `decision` is derived: `sdlc_match` → hard/soft by §6,
`gsd_autonomous` → `gsd_handoff`, all others → `pass`.

## 5. Classifier parity wrapper (D)

### 5.1 Shape in both copies

The boolean classifiers stay the oracle — `classifyPrompt` (`hooks.ts:49-56`) and
`classify()` (py:54-76) keep their signatures and semantics. Each copy gains one thin
structured wrapper beside it:

- TS (`omp/src/hooks.ts`): `classifyEngagement(text, facts) → {decision, reason, pattern,
  scope}`, where `facts` carries the session/env/repeat signals `swarmContext` already
  computes. `swarmContext` is refactored to consume the wrapper instead of calling
  `classify` directly; its injected `classify` seam (`hooks.ts:152`) remains for tests.
- Python (`hooks/user_prompt_submit.py`): `classify_engagement(prompt, env) → dict` with
  the same keys. Where `swarm.signal_detector` is importable, its boolean result is the
  oracle for rows 7-8 and the wrapper derives `reason`/`pattern` by re-running the ordered
  branch checks of §4.1 locally; if the derived branch ever disagrees with the oracle
  boolean, the oracle wins, `reason` degrades to `sdlc_match`/`no_sdlc_match` and
  `pattern` to `NONE` (agreement is asserted by T3, §9 — disagreement is a test failure,
  not a runtime mode).

### 5.2 Uplift `<ORIGINAL>` — closing the known Python gap

Both wrappers classify `classifiedText(prompt)`, not the raw prompt:

- TS already does this (`hooks.ts:94-119,160-165`); no change.
- Python gains a stdlib-only port of the same extraction: ASCII-case-insensitive forward
  scan for `<original` with an identifier-boundary check (the U+0130 index-shift hazard,
  `hooks.ts:64-87`), entity decode in the TS order (`&lt; &gt; &quot; &apos;`, `&amp;`
  last, `hooks.ts:110-116`), and the same uplift-root gate (`UPLIFT_ROOT`, py:18 /
  `hooks.ts:59`). Non-uplift prompts return unchanged. This removes the py:16-18
  “wrapped prompt is silent” fallback divergence for the wrapped-SDLC case; the delegate
  path is unchanged. Extraction failure → classify the raw prompt (mirrors
  `hooks.ts:161-165`), never throw.

### 5.3 Fixture corpus additions (pinned in both copies)

Existing corpus (15 positive / 20 negative, `classifier_prompts.json:2-40`) is untouched.
Add exactly 7 cases — one per `reason`, plus the uplift case — each annotated in the
fixture with its expected `{decision-class, reason}` so both test suites assert the same
expectation (the implementing task chooses the annotation key; it must not change the
meaning of existing `positive`/`negative` entries):

| # | New case (prompt) | Expected `reason` |
|---|---|---|
| F1 | `implement rate limiting for the login endpoint and update the two route handlers` | `sdlc_match` |
| F2 | `the quarterly report is on the shared drive` | `no_sdlc_match` |
| F3 | `can you refactor the payment module?` (question form pre-empts the SDLC verb — cf. existing negative `can you add a feature flag…`, fixture:26) | `question_or_trivial` |
| F4 | `explain only: migrate the orders table` (cf. fixture:31) | `opt_out_or_dispatch` |
| F5 | `/gsd-autonomous` handled at wrapper level is row 2; the pinned prompt-level `suppressed` case is `<system-reminder>implement the billing feature</system-reminder>` (cf. fixture:36) | `suppressed` |
| F6 | `/gsd-autonomous` (cf. fixture:34) | `gsd_autonomous` |
| F7 | `<BUILD_PROMPT><ORIGINAL>implement the audit log exporter</ORIGINAL></BUILD_PROMPT>` — classified on the extracted ORIGINAL (`hooks.ts:89-93`), so both copies engage | `sdlc_match` (uplift ORIGINAL) |

Session-level suppression (row 1) and repeat suppression (row 3) cannot be expressed as
bare prompts; they are pinned by unit tests with env/session facts (T4, §9), not by the
corpus — the corpus `suppressed` case (F5) pins the prompt-level branch.

## 6. Trigger rule — hard vs soft route (D)

### 6.1 Deterministic scope estimate

From the classified text only; no LLM, no filesystem access, same algorithm both copies:

- `files` = count of **distinct** path-like tokens: backticked spans containing `/` or a
  known extension, plus bare tokens matching
  `[\w.-]+/[\w./-]*\.\w+` or `[\w.-]+\.(ts|tsx|js|jsx|py|rs|md|json|toml|yaml|yml)`.
- `lines` = the maximum explicit line quantifier matching `(\d+)\s*(lines?|loc)\b`
  (case-insensitive), else `0` (unknown, not an estimate).
- Hard iff `files > 3 OR lines > 50` (strictly above R2's default; exactly 3 files /
  exactly 50 lines is soft). No explicit signal ⇒ `files = lines = 0` ⇒ soft: Phase 1
  never hard-routes on a guess, and §7 is the corrective for under-estimates.

### 6.2 Hard route (above threshold) — in `omp/src/index.ts`'s hook path

The `before_agent_start` handler (`index.ts:77-84`) appends the existing `SWARM_CONTEXT`
**unchanged** (`hooks.ts:24-35`). That text is the constructed batch shape, verbatim in
effect: *call `task` exactly once; `context` is the (non-empty) request; `tasks` is one
item `{agent: "a01-orchestrator", task: <same request>, solutionSpace: <one-sentence
goal>}`; a pre-signed `/swarm` envelope replaces the task text unchanged with a summary
`context`.* Phase 1 adds no second hard payload and the extension still dispatches
nothing itself (§2, TOOL-01). The event records `decision: "engage_hard"`.

### 6.3 Soft route (at or below threshold)

Same handler appends a new `SWARM_CONTEXT_SOFT` string (new constant beside
`SWARM_CONTEXT`, `hooks.ts:24`): read-only discovery and at/below-threshold work may
finish inline with `read`/`grep`/`glob`; routing through A01 in the §6.2 batch shape is
available when the work grows, and a specialist spawn — not the whole request — is what
waits if A01 cannot dispatch (the standing rule already in `SWARM_CONTEXT`,
`hooks.ts:27-29`). Exact wording is the implementing task's, subject to those three
properties and T6 pinning. The event records `decision: "engage_soft"`. The Python
hook's injected `CONTEXT` (py:32-39) is context-only by design (py:93-96) and stays so:
it gains the event, not a hard route — hard/soft distinction is an omp-surface concern
in Phase 1 (§8).

### 6.4 Kill switch and GSD (unchanged)

- `SWARM_DISABLED=1`: factory returns before registering anything (`index.ts:33-35`);
  with no handler registered there is no decision and **no event**. Python prints `{}`
  (py:87-89) and likewise emits no engagement event (its decision was never made).
- `/gsd-autonomous`: `GSD_HANDOFF` appended exactly as today (`hooks.ts:166-169`), event
  `decision: "gsd_handoff"`. GSD owns the milestone; swarm does not block that loop (R6).

## 7. A01 preflight depth probe (D)

Before `swarm_plan`, inside the drafted correlation (R3), A01 runs a deterministic
preflight probe over the brief it received via the §6.2 batch shape:

- **Inputs:** the brief text, the §6.1 estimate recomputed by A01 (same algorithm — A01
  does not trust the hook's `scope`), and dispatch-depth facts: whether the requesting
  session is itself a swarm child (`SWARM_CHILD`/swarm-slug session), and whether the
  brief asks A01 to plan work that itself requires a further orchestrator layer.
- **Fail condition (only):** depth — the requester is not top-level, or the planned
  decomposition would exceed one orchestrator layer (A01 → specialists a02–a30, who
  never re-plan). Size alone never fails the probe: above-threshold size is what the
  hard route is *for*.
- **On failure:** A01 returns `state: "BLOCKED"`, `needs: "depth"` (task.result shape;
  `needs` naming the depth fact that failed) **before** any `swarm_plan` call — no plan
  rows, no dispatch, no partial wave. The engagement event for the prompt already exists
  (§3); the probe outcome is A01's own task result, not a second engagement event.
- **On success:** A01 proceeds to `swarm_plan` exactly as `SWARM_CONTEXT` prescribes
  (`hooks.ts:32`: continue only on `execution_assignment_verified`).

Probe implementation ownership is A01's dispatch path in the follow-on milestone; this
node specifies its contract only. Its depth cap composes with, and does not replace, the
guard's existing depth-cap stage (N1 §2 C5).

## 8. Unknowns (not asserted; implementing task must resolve)

1. **Bridge script name/shape** for the event write (§3.4): new `Script` union member vs
   reuse of an existing log tool — decided against `omp/src/bridge.ts`, which was not a
   target read for this node.
2. **`swarm.signal_detector` semantics** (delegate path, py:60-62): whether it already
   extracts `<ORIGINAL>`; §5.2 specifies the fallback, the delegate's internals are
   unverified here.
3. **Cross-surface double-handling** (§3.3): whether omp and the Python hook can both
   fire for one prompt in any supported host; dedupe is consumer-side until proven.
4. **Existing test pins** on `SWARM_CONTEXT` bytes and on `classify`'s injected seam —
   the implementing task must read the omp/Python test suites before choosing
   `SWARM_CONTEXT_SOFT` wording and the fixture annotation key (§5.3).
5. **Python hard route**: deliberately deferred (§6.3); whether the Claude-Code surface
   ever needs §6.2 semantics is a milestone decision, not assumed here.

## 9. Test list (for the implementing task; not run by this node)

| # | Test | Pins |
|---|---|---|
| T1 | Corpus parity: every `classifier_prompts.json` case (incl. F1-F7) run through both wrappers; assert equal `decision` class, `reason`, `pattern`. | AC-42218-2, §5 |
| T2 | Hash vector: known prompt → known `sha256:` digest of its classified text; uplift prompt hashes the extracted ORIGINAL, not the wrapper; event line contains no prompt substring. | §3.1 |
| T3 | Oracle agreement: delegate-available and fallback Python runs give identical wrapper output on the corpus (incl. accented `fixé` case, fixture:17, `re.ASCII` parity). | §5.1 |
| T4 | Suppression facts: `SWARM_CHILD=1`, `SWARM_AGENT`, swarm-slug session, and repeat-context each yield `pass`/`suppressed` and no context injection (existing behaviour, now also evented). | §4.1 rows 1,3 |
| T5 | Boundary: `files` 3→soft / 4→hard; `lines` 50→soft / 51→hard; either-signal-alone hard; no-signal soft; duplicate path mentions count once. | §6.1 |
| T6 | Hard payload byte-equal to today's `SWARM_CONTEXT`; soft payload contains the inline-discovery allowance and the batch shape reference; neither dispatches from the extension. | §6.2-6.3 |
| T7 | `SWARM_DISABLED=1`: omp factory registers no tool/command/hook (existing pin), Python prints `{}`; no event line appended by either. | §6.4 |
| T8 | GSD: `/gsd-autonomous` → `GSD_HANDOFF` byte-identical, `decision: "gsd_handoff"` event; `/gsd-autonomous workflowz …` does not take the GSD branch (cf. fixture:35). | R6 |
| T9 | Fail-open: classifier throws, bridge throws, sink unwritable → prompt untouched, handler returns `undefined`/`{}`, failure logged, no engagement event on classifier throw, exactly one attempt (no duplicate line) on sink retry paths. | R5, §3.5 |
| T10 | Event schema: every emitted line parses, has exactly the §3.1 core fields, `reason ∈` 6-value enum, `ts` is UTC `Z` format, `scope` present iff `sdlc_match`. | AC-42218-1 |
| T11 | Preflight: child-session requester and two-layer brief each → `BLOCKED`/`needs: "depth"` with zero `swarm_plan` calls; above-threshold top-level brief passes the probe. | §7 |
| T12 | Ordering/dedupe: two surfaces emitting for one `prompt_hash` are consumer-dedupable on `(prompt_hash, decision)`; append failure mid-line never produces a partial JSON line (single write call per event). | §3.3-3.4 |

## 10. Return path

1. This doc is the node's only output (plus the task result to A01/Main). No code, no
   tracker write, no gate run.
2. **Return to:** A01 (orchestrator) / Main for planning graph `ut-2176909abe`. Downstream
   nodes consume §1 as binding rulings, §§3-7 as the implementation contract, §8 as their
   evidence backlog.
3. **Program start condition:** the program executes as a new milestone **after v2.4**
   (R1), opened under a drafted correlation (R3), with Phase 1 implemented in this order:
   parity wrapper + fixtures (§5) → event schema via bridge (§3) → hard/soft trigger in
   `omp/src/index.ts` (§6) → A01 preflight probe (§7).
4. **Implementing owners (not this node):** A05 (omp TS hook/index + bridge request,
   Python hook wrapper) with A08 test suites from §9 and A09 review; A01 seat owns the
   §7 probe contract's implementation. First task resolves §8 item 1 before any event
   code is written.
5. **Blocked/unknown handling:** if any §8 item blocks an implementing task's acceptance
   criteria, that task returns BLOCKED naming the §8 item, rather than guessing.

## 11. Traceability

| Requirement | Design | Verified by (implementing milestone) |
|---|---|---|
| AC-42218-1 | §3 (schema, bridge, fail-open eventing) | T2, T9, T10, T12 |
| AC-42218-2 | §4-5 (6-value reason, wrappers, F1-F7) | T1, T3, T4 |
| AC-42218-3 | §6 (estimate, hard/soft, kill switch) | T5, T6, T7 |
| AC-42218-4 | §3.5, §7 (fail-open, BLOCKED `needs: depth` before plan) | T9, T11 |
| AC-42218-5 | §6.4, R6 | T8 |
| N1 R1-R4 inheritance | §1 R1-R3, §10.3 | Milestone intake re-verification |
