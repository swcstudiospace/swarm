# omp harness port (pstack → omp)

omp port of `pstack/docs/harness/claude-code.md`. Same pattern: **read the
leaf `SKILL.md` by absolute path; never invoke a loader that refuses pstack
skills**. omp has no slash-command skill loader — it has an extension factory
(`createSwarmExtension`) plus registered commands (`/swarm`, `/swarm-status`)
plus `before_agent_start`-injected context. pstack skills are slash-command
loaded (`/poteto-mode`, `/<skill>`), so the adapter reads them directly.

`<pstack>` below = the folder holding `skills/` + `docs/`. In dev that is
`/root/src/repos/pstack`; in prod it is the installed plugin dir (see Paths
table fallback).

## Tool table

| Cursor / pstack name | omp name | Notes |
| --- | --- | --- |
| `Task` (spawn subagent) | `task` tool (dispatch w/ signed `task.assign`; `/swarm` for the top-level brief) | Brief stands alone: goal, scope, slice, verify method, report shape (`PASS` / `ISSUES` / `BLOCKED` + evidence). Never send an unsigned payload copy. |
| `AskQuestion` | plain-text question in reply | Dropped with say-so: omp has no `AskQuestion` equivalent; `-p` / headless likewise. |
| todolist tool | todo list in dispatch brief + per-phase updates | Use host todo facility only if the session offers it. Dropped with say-so when absent: steps travel in the brief. |
| `Grep` / `Glob` | `rg` via shell (`Bash`) when the session lacks them | Same as claude-code row. |
| `Skill`-tool skill run | `Read` leaf SKILL.md and follow it | The registry refuses most pstack skills; `skill://` is the swarm catalog (`swarm-cooperative-cancel`, `swarm-handover-*`, …), not pstack. Never route pstack skills through it. |
| Type `/poteto-mode` or `/<skill>` | `Read <abspath>/skills/poteto-mode/SKILL.md` (once per session), then `Read <abspath>/skills/<name>/SKILL.md` per triggered skill | No `Skill`-tool equivalent exists in omp. |
| Bundled skill at `../<name>/SKILL.md` | Same relative layout, always resolved to an **absolute path** at kickoff time | See § Worker-kickoff rule below. |
| Playbook `playbooks/<title>.md`, steps → todolist | `Read <abspath>/skills/poteto-mode/playbooks/<title>.md`, copy steps into the run's todo list | omp: keep the list in the dispatch brief / reply; `TodoWrite` only if the session offers it. |
| `~/.cursor/rules/pstack-models.mdc` role lines | `docs/harness/pstack-models.omp.md` (`<abspath>` + per-role lines; absent line = skill default) | Claude-code precedent: separate rules file, whole-file overwrite, never merged into session prompt. |
| Cursor-only (Automations, Bugbot, cloud agents, built-in PR tool) | `Skipped in omp: <step>. <reason>.` then continue | Placeholder + name for missing artifacts (same rule as claude-code.md §Cursor-only). |

## Subagent-field table

| pstack field / value | omp handling | Notes |
| --- | --- | --- |
| `subagent_type: "poteto-agent"` | `task` dispatch with pstack-style brief + line-1 header (no `poteto-agent` lane exists in omp; routed skills set their own lane) | Respect routed skills' lane the way poteto-mode respects `interrogate` / `swarm` overrides. |
| `subagent_type: generalPurpose` | default `task` child lane | pstack `swarm` skill's fan-out lane. |
| `run_in_background: true` | omit (children run async; `/swarm` hold / timeout governs) | Same as claude-code row. Dropped with say-so. |
| `readonly: true` | brief-scoped read-only instruction + `git status` check after | Dropped as a field with say-so: no omp `Explore`-lane guarantee; state the constraint in the brief. |
| `environment: "cloud"` / `cloud_base_branch` | worktree checkout instruction naming branch / commit in the brief | Dropped as fields with say-so: omp has no Cursor-cloud lane; same mapping as claude-code `isolation: "worktree"` row. |
| `resume` | fresh dispatch with earlier result + directives pasted in | Same as claude-code row (fresh-subagent default; resume only for costly-to-move state). |

**MUST NOT pass rejected fields.** Unmapped Cursor fields are dropped with a
say-so; never pass a rejected field / value.

## Models table

Cursor slugs (`claude-opus-5-5-xhigh-fast`, `claude-opus-5-5-high-fast`,
`claude-fable-5-2-high`, `gemini-4-neon-xhigh`) MUST never reach the omp /
`task` API: map per role, then fall back down the chain (see
`docs/harness/pstack-models.omp.md` § fallback chain):

1. Role line in `pstack-models.omp.md` (`<model> <effort>`) wins.
2. Else the skill's default slug mapped (`-fast` dropped; family → omp family).
3. `auto` / `inherit-parent` ⇒ omit model (run on parent / session model).
4. Non-Claude (`gemini-*`, …) ⇒ omit model, say so.
5. Rejected slug ⇒ never retry it; use step 1 → skill fallback → closest valid
   slug from the error message (same rule as poteto-mode Subagents + swarm
   Phase A).
6. Fable 5.2 outside a panel only when the user named it or two same-brief Opus
   xhigh runs failed its check; say which (poteto-mode rule, unchanged).
7. Verification runs on the `swarm workers` model (default
   `claude-opus-5-5-high-fast` ⇒ mapped equivalent).

## Paths table

| What | Dev | Prod fallback |
| --- | --- | --- |
| `poteto-mode` skill dir | `/root/src/repos/pstack/skills/poteto-mode` | Search the plugin dir for a path ending in `skills/poteto-mode/SKILL.md`; highest `.cursor-plugin/plugin.json` `version` wins. |
| Leaf skill | `/root/src/repos/pstack/skills/<name>/SKILL.md` | Same fallback under the winning plugin dir. |
| Playbooks | `/root/src/repos/pstack/skills/poteto-mode/playbooks/<title>.md` (kebab case) | Same fallback. |
| Role model lines | `docs/harness/pstack-models.omp.md` (this repo) | Whole-file overwrite on setup; never merged into the session prompt. |
| Transcripts / store | omp session store (host-owned) | Never assumed to be Cursor paths. |

## Worker-kickoff equivalent (absolute skill path rule)

`before_agent_start` injects `## AgentSwarm` only into top-level SDLC turns,
and `runtimeContext` only into swarm-slug sessions — neither carries pstack
operator rules into a `task` child. So the kickoff carries them:

1. Every `task` dispatch that runs pstack style opens with line 1:
   `Read <abspath>/skills/poteto-mode/worker.md before anything else.`
   where `<abspath>` is the absolute path of the `poteto-mode` skill folder
   resolved by the dispatcher (repo checkout first, plugin fallback second).
2. The brief also carries `poteto-mode SKILL.md absolute path:
   <abspath>/SKILL.md` for any `poteto-agent`-equivalent delegate.
3. Fallback: with no path, search the plugin dir for a path ending in
   `skills/poteto-mode/SKILL.md`; highest `.cursor-plugin/plugin.json`
   `version` wins; no file ⇒ stop and report to the dispatcher (never invent
   rules, never proceed on memory).
4. Dispatch guard: the adapter's injected header carries a marker
   (e.g. `[pstack-adapter:dispatch]`) so `before_agent_start` never re-steers
   an adapter dispatch turn.

## omp-only section

- `SWARM_DISABLED=1` registers nothing: no tools, no `/swarm` or
  `/swarm-status` commands, no widgets, no hooks. The adapter MUST check this
  first — a disabled session takes no pstack dispatch path.
- Dispatch marker: `DISPATCH_MARKER = "[agent-swarm:dispatch]"` so the hook
  never re-steers a dispatch turn. The pstack-adapter header marker
  (`[pstack-adapter:dispatch]`) serves the same purpose for adapter turns.
- `before_agent_start` non-interference: `classifyPrompt` (SDLC regex) +
  `swarmContext` (appends `## AgentSwarm` once per top-level SDLC turn) +
  `runtimeContext` (appends `## AgentSwarm runtime` + `Runtime root:` only for
  swarm-slug sessions) MUST NOT rewrite, wrap, or append operator rules to an
  adapter dispatch turn. Adapter briefs stand alone; any hook output on such a
  turn is a bug, not a feature.
