# pstack role model lines (omp)

Whole-file overwrite on setup. Keep out of `CLAUDE.md` / `AGENTS.md`
equivalents — this file is the only place role lines live, and it is never
merged into the session prompt (claude-code precedent: separate rules file).

`<pstack>` = `/root/src/repos/pstack` in dev; installed plugin dir in prod
(see `docs/harness/omp.md` Paths table).

## Role lines (`<model> <effort>`)

| Role | Line | Notes |
| --- | --- | --- |
| worker (default) | `claude-opus-5-5 high` | `poteto-agent` default `claude-opus-5-5-xhigh-fast`, mapped (`-fast` dropped; family → omp family). |
| verification | `claude-opus-5-5 high` | Runs on the `swarm workers` model (default `claude-opus-5-5-high-fast` ⇒ mapped equivalent). Verifier ≠ author. |
| interrogate / panel | `claude-fable-5-2 high` | Fable 5.2 outside a panel only when the user named it or two same-brief Opus xhigh runs failed its check; say which. |
| fast / background | `auto` | `auto` / `inherit-parent` ⇒ omit model (run on parent / session model). |

Absent line = skill default (mapped per § Fallback chain, step 2).

## Budget line

Max wall-clock per `task` dispatch is set by the dispatcher per run; role
lines above carry no budget. A run that exceeds its budget stops and reports
to the dispatcher — it never silently narrows scope.

## Defaults (= poteto-mode Subagents defaults)

- `run_in_background: true` ⇒ omitted in omp (children run async; `/swarm`
  hold / timeout governs).
- Agent mode; file pointers, not inlined context.
- Explicit model per role (table above); absent line = skill default.

## Fallback chain

Cursor slugs MUST never reach the omp / `task` API. Map per role, then fall
back down:

1. Role line in this file (`<model> <effort>`) wins.
2. Else the skill's default slug mapped (`-fast` dropped; family → omp
   family).
3. `auto` / `inherit-parent` ⇒ omit model (run on parent / session model).
4. Non-Claude (`gemini-*`, …) ⇒ omit model, say so.
5. Rejected slug ⇒ never retry it; use step 1 → skill fallback → closest valid
   slug from the error message (same rule as poteto-mode Subagents + swarm
   Phase A).
6. Fable 5.2 outside a panel only when the user named it or two same-brief
   Opus xhigh runs failed its check; say which (poteto-mode rule, unchanged).
7. Verification runs on the `swarm workers` model (default
   `claude-opus-5-5-high-fast` ⇒ mapped equivalent).
