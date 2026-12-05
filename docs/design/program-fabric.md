# Enhancement program — Swarm on the fabric (W1–W8)

Ref: enhancement brief (raw prompt). Status per unit: `open` / `merged <PR>`.
Fail-open discipline holds throughout: fabric/Realm absence degrades, never halts.
Greptile review skipped per owner standing policy; merge only on full green CI.

- [ ] **W1** Swarm reads the fabric — frontier cross-check (drift event, local governs), cost-history wave ordering (long-poles first, source-tagged estimates, predicted makespan logged), cross-session claims via substrate_lease. Core: `swarm/fabric.py`; integration: plan-time + wave-boundary call sites, brief line.
- [ ] **W2** Workbooks in lanes — digest-addressed workbook ref accepted by swarm_plan (E-CONTRACT on mismatch), lane brief = workbook render (capability-checked steps), step transitions via ingest keyed digest+step, gate evidence slots, rework delta reopens only failed/pending steps.
- [ ] **W3** Realm lanes — sandbox requirement on work units, Realm resolution at dispatch, fail-closed REALM_NOT_ACTIVE as typed lane failure, sandbox id in claim + handover provenance + tee session id.
- [ ] **W4** One FSM discipline — versioned mapping table (task ↔ run ↔ WorkflowStage ↔ Ultrathink phase) as data, conformance suite over the three tables, restart re-derivation, HTIL burn identity (local ≡ fabric).
- [ ] **W5** The Rust decision on data — per-route shadow runs (python vs _native equivalence + latency), per-route flip/keep in discuss from numbers, gsd_engine build+pin or delete, crate reachability map in CI.
- [ ] **W6** Waiting is a state with a reason — required waiting_reason (deps/lease/gate/htil/capacity/sandbox), local stall vs held verdict, fossil replay fixture.
- [ ] **W7** Recall-fed lanes + span telemetry — advisory recall packs at assignment, measured rework/first-pass delta, sampled span tee (all gates, all failures, 1-in-N tool spans).
- [ ] **W8** Dogfood — GSD PLAN.md step binding, per-node pstack bundles within policy ceiling, this program registered as a graph, STATE.md generated from graph + git truth.

Execution order: group 1 (W1-core, W4, W5, W6) in parallel — disjoint files.
Group 2 sequential (shared-file ownership): W1-integration → W2 → W3 → W7 → W8.
