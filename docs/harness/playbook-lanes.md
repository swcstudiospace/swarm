# Playbook → swarm-lane mapping

Swarm patterns: `feature | hotfix | dependency | cloud-native | cluster | web3 |
parallel` (`omp/src/tools.ts` PATTERNS). Lanes: swarm agents A02–A15; pstack
runners stay `task` children with pstack briefs (they are not swarm lanes).

Playbooks live at `/root/src/repos/pstack/skills/poteto-mode/playbooks/`
(dev; installed plugin dir in prod). Read by absolute path; copy steps into
the run's todo list (brief / reply; `TodoWrite` only if offered).

| Playbook (`poteto-mode/playbooks/`) | Swarm pattern | Lane / runner | Verifier | Drop / skip notes |
| --- | --- | --- | --- | --- |
| `feature.md` | `feature` | A03 design → `task` implementers; contested → `interrogate` equiv; PR via `opening-a-pr.md` | verifier ≠ author; re-check `git patch-id` after rebases | Throughput checkpoint (4 todos) stays in the brief; single-owner vs parent-fan-out rule unchanged. |
| `bug-fix.md` | `hotfix` | `task` worker + reproducer-first brief | reproducer re-run | `attack-the-premise` after 2 same-premise failures (poteto rule). |
| `investigation.md` | `feature` (time-boxed) or `parallel` (slices) | read-only `task` brief(s), one writable output each | SHA + method in brief when verifying commits (swarm Phase A rule) | Read-only briefs; each arm writes exactly one output. |
| `perf-issue.md` / `hillclimb.md` | `feature` | `task` worker, measurement brief (sample count, what one sample is, order) | `benchmark-checklist` + `explain-the-number` before trusting numbers | No number trusted without checklist + explanation. |
| `prototype.md` | `parallel` (race arms) or `feature` | N `task` runners, declared `first pass` / `rank all` / `best-of` | rank-all arms compared on the declared criterion | Fork-settling rule routes here, not to questions. |
| `refactoring.md` | `feature` | A03 shape → single `task` owner, checkpoint inline | `sequence-verifiable-units`: build + verify + commit per unit | One owner; no fan-out. |
| `eval.md` | `parallel` | `task` gauntlet arms, aggregated report | result table + gaps; gap ≠ pass | A gap is never a pass. |
| `babysit.md` | — (no pattern; status loop) | dispatcher loop, no lane | dispatcher review | Modes `drive` / `threads-only` / `check`; never rebase / retarget / force-push; Bugbot triage skeptical per `references/bugbot-triage.md`. |
| `shipping.md` | — (merge frontier; gated by verdicts) | dispatcher + one verifier per PR (verifier ≠ author) | verdict covers a patch: re-check `git patch-id` after rebases; land contiguous verified run bottom-up | `Skipped in omp` for cloud-agent verifier steps (use worktree `task` verifiers instead). |
| `autonomous-run.md` / `autopilot-*.md` / `session-pickup.md` / `pause-safely.md` / `multi-phase-plan.md` / `worktree-cleanup.md` / `opening-a-pr.md` | per inner playbook | dispatcher owns the loop | per inner playbook | `pause-safely` / `session-pickup` map to handover emit / intake (`swarm-handover-*`), not to memory-file copies. |

Dropped without replacement: Cursor Automations (`update_state`, routine
wakes, `SendToUser`), Bugbot configuration steps with no Bugbot check /
comment, Cursor cloud-agent dashboard / machine steps — each with a
`Skipped in omp:` line.
