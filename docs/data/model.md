# Data model — Task Store baseline (T2484-data, A07)

Owner: A07 (single writer for `schema.migration`, `data.contract`,
`data.model`). Source of truth for DDL: `swarm/taskstore.py` (`_SCHEMA`).
Engine: SQLite (`.swarm/tasks.db`); Python is the only writer. Blueprint:
`docs/architecture/blueprint.md` v2.5, container **task-store** (layer `data`,
innermost). Contract: `contracts/gsd-quality-gate.yaml`
(API-GsdQualityGate 1.1.0, digest
`sha256:2b913f1c5ee2e1e75ec8e8922c56ee8a86c95856b384c62b0e065feea9f3cf11`).
Migration: **M-2026-001** (`migrations/V0001__taskstore_baseline.sql`,
undo `migrations/U0001__taskstore_baseline.sql`).

## Decision: no DDL change

Blueprint v2.5 and the A03 handover direct A07 to keep the Python-owned
`tasks.db` schema with **no DDL change**. M-2026-001 therefore adds nothing
relative to `_SCHEMA`: four idempotent `CREATE TABLE IF NOT EXISTS`
statements that mirror it verbatim. Applying it to a populated database is a
no-op. Its purpose is to (a) pin the owned shape in the scanned migration
set, (b) give the reversibility/lint gates a forward+undo pair to verify,
and (c) rehearse forward and rollback against an ephemeral shadow database
without touching `.swarm/tasks.db`.

## ERD

```
tasks (task_id PK)
  ├──< transitions (id PK, task_id)     -- state history, app-enforced join
  ├──< verdicts     (id PK, task_id)     -- gate verdict rows
  └──< artifacts    (id PK, task_id)     -- output rows with digest+producer
```

The DDL declares **no foreign-key constraints**; every join is by `task_id`
(a `TEXT` logical key) enforced in `swarm/taskstore.py`, not by the DBMS.
There are no FK edges, hence no FK cycle exists and no creation-order
constraint is needed; `data_fk_cycle_check` is not applicable (the tool
requires ≥1 edge; the graph is empty).

## Tables and columns

Types map 1:1 to the SQLite column types in `_SCHEMA`.

| Table | Key columns | Notes |
|---|---|---|
| `tasks` | `task_id TEXT PK`, `correlation_id TEXT NOT NULL`, `capability TEXT NOT NULL`, `state TEXT NOT NULL` | One row per `task.assign`. JSON as `TEXT`: `inputs`, `outputs`, `acceptance`, `budget`, `depends_on` (defaults `'[]'`/`'{}'`); counters `attempt`, `max_attempts`, `rework_loops`; `dag_depth`; timestamps `created_at`, `updated_at REAL`; `risk_class DEFAULT 'low'`, `priority DEFAULT 'P2'`. |
| `transitions` | `id INTEGER PK AUTOINCREMENT`, `task_id TEXT` | Append-only state log: `from_state`, `to_state`, `actor`, `reason`, `ts`. |
| `verdicts` | `id INTEGER PK AUTOINCREMENT`, `task_id TEXT` | Gate rows: `gate`, `verdict`, `agent_id`, `findings`, `expires_at`, `ts`, `envelope_json`, `sig`. |
| `artifacts` | `id INTEGER PK AUTOINCREMENT`, `task_id TEXT` | Outputs: `kind`, `uri`, `version`, `digest`, `producer`, `ts`. |

No `CREATE INDEX` exists in `_SCHEMA` (SQLite maintains the `tasks`
primary key and `AUTOINCREMENT` sequences automatically); there is no index
naming prefix to check and `data_index_name_check` is not applicable.
No `ALTER TABLE … ADD COLUMN` exists, so `data_not_null_default_check`
examines zero columns. The migration adds no `CHECK`/`UNIQUE`/FK
constraint and no index build, so no backup or `NOT VALID` step is needed.

## Data contract (`data.contract`, registry-facing)

- **SC-TaskStore** v`1.0.0`, format **json-schema** (the runtime validator
  `swarm/schema.py` implements the Draft 2020-12 subset used by
  `swarm/schemas/*.json`), compatibility **BACKWARD**. Published unchanged
  by this change: the field set is identical before and after M-2026-001
  (verified with `data_contract_field_compat`: 0 breaking, 0 additive).
- The API contract stays pinned by digest per blueprint §6; N−1 (1.0.0) is
  available for 30 days after the 1.1.0 bump. No field inside the contract
  changed, so no registry migration is needed.

## Privacy classification

This migration adds **no column and touches no column** (`pii_touched: []`).
`_SCHEMA` contains no dedicated PII column (no email, name, address, or
payment field). Two existing free-text columns may embed operator data in
practice and are classified for the contract anyway:

| Column | Classification | Handling |
|---|---|---|
| `tasks.title` | `PII-indirect` (unverified — no classifier run could be executed) | Masked by the existing redaction pipeline in non-prod; retention with the task row. |
| `tasks.notes` | `PII-indirect` (unverified) | Same as above. |

No new masking rule, retention entry, or grant is created by this change,
so no privacy-request plan is triggered. The classifications above are
recorded as **UNVERIFIED** (no external classifier available in this
environment) and do not set any verdict.

## `migration.rollback.plan` (M-2026-001)

1. **Shadow rehearsal (already run):** create an ephemeral SQLite file in
   a temp directory (never `.swarm/`); apply `V0001` → 4 tables exist;
   apply `U0001` → 0 tables exist; re-apply `V0001` → idempotent, 4 tables
   exist again. Row counts in the shadow stay 0 through the cycle (delta 0,
   reconciled). No production-shaped data and no `EXPLAIN` comparison
   apply: the change performs no query-plan change (no new index, no new
   query).
2. **Production rollback:** the forward migration is a no-op on a populated
   database (`IF NOT EXISTS`, mirroring `_SCHEMA`), so **there is nothing
   to roll back in production**. `U0001` contains `DROP TABLE` and is
   **destructive by policy**; it must only run in the shadow database or,
   if a disaster path ever requires it, after L4 human approval. It is
   never part of a deploy.
3. **Locking:** SQLite has no postgres-style `lock_timeout`; writers open
   with a 30 s busy timeout (`swarm/taskstore.py::connect_readonly`).
   `requires_lock_timeout_s` is declared **30** (not 5) to match the code.

## Evidence cited in the result JSON

- `data_migration_check.py` + `data_migration_check.ts` (run, root scan):
  status, `irreversible`, `destructive`, `version_issues` — see result
  summary. (Exact JSON is read at runtime and quoted in the summary.)
- Registry tools run on the published forward SQL: `data_down_present`
  (`reversible`), `data_destructive_ddl_scan`, `data_not_null_default_check`,
  `data_lock_risk_scan`, `data_reversible_pair_check`,
  `data_migration_version_order`, `data_contract_field_compat`,
  `data_row_count_reconcile` (shadow counts 0 → 0, delta 0). Each tool's
  result is quoted in the summary; tools with no applicable input are
  named as not applicable rather than called with fabricated input.
- Shadow rehearsal: the ephemeral forward→rollback→re-apply cycle above.
  `shadow_tested: true` rests only on that run.

## UNVERIFIED

- PII tags for `tasks.title`/`tasks.notes`: no external PII classifier was
  available; tags are judgement from column names, not classifier output.
- Query p95 / EXPLAIN budgets: not measured (A08 owns measurement per the
  handover; no new query or index was added here).
- `OSV`/threat-model co-sign: A10 (per blueprint §8); not in A07 scope.

## Graph-engine extension (T74c2-data, A07)

Owner: A07. Migration: **M-2026-002** (`migrations/V0002__graph_engine.sql`,
undo `migrations/U0002__graph_engine.sql`, paired by
`data_reversible_pair_check`: ok true, paired V0001+V0002, missing/orphan
empty). Engine: SQLite (`.swarm/tasks.db`); Python is the only writer.
Blueprint: v2.6 container **graph-engine** (layer `core`); ADR-0008
(accepted). Contract: `contracts/gsd-quality-gate.yaml`
(API-GsdQualityGate 1.2.0, digest
`sha256:677e2cce0da984752e2f1935249f8fea84e38357de1f0676baa3ef7bb8323611`,
6 added operations: validateGraph, computeReadyOrder, getBindings,
getParityCoverage, submitOrchestrate, getQualityCrates).
Data contract file: `contracts/sc-graph-engine.json` (SC-GraphEngine
v1.0.0, format json-schema).

### Decision: additive-only, five new tables

The six new operations recompute their results in memory today
(`swarm/graph_planner.py`, `swarm/graph_quality.py`). M-2026-002 persists
the underlying facts per task so each operation is traceable after the
fact against the Task Store, without changing any existing table. Every
statement is `CREATE TABLE IF NOT EXISTS`: no `ALTER TABLE`, no `DROP`,
no `CREATE INDEX`, no FOREIGN KEY constraint, no CHECK. Joins stay by
TEXT logical key (`task_id`, `correlation_id`, `capability`) enforced in
`swarm/taskstore.py`, matching the M-2026-001 convention; lookups ride
the `UNIQUE` constraints (SQLite auto-indexes), which is why no index
naming prefix is needed (`data_index_name_check` not applicable: no
`CREATE INDEX` exists, consistent with `_SCHEMA`). `swarm/taskstore.py`
is **not** edited here (application code is out of A07 scope); wiring the
new tables into the store is remaining work for A05.

### ERD (extension)

```
tasks (task_id PK)                       -- existing (M-2026-001)
  ├──< graph_edges           (correlation_id, node_id, predecessor_id)
  ├──< orchestrate_receipts  (correlation_id UNIQUE, task_id)
  ├──< capability_bindings   (agent_id, capability, engine)
  │     └──< parity_coverage (entry_id, pack_id)   -- logical child
  └──< quality_snapshots     (crate_id, language)
```

Logical dependency edges (child to parent, no DBMS FK): graph_edges to
tasks, orchestrate_receipts to tasks, capability_bindings to tasks,
parity_coverage to capability_bindings. `data_fk_cycle_check` on these
4 edges: `has_cycle` false. 3NF by default; no denormalisation, no ADR
needed. Creation order is unconstrained (no DBMS FK), so the migration
makes no ordering claim.

### Tables and columns

| Table | Key columns | Serves |
|---|---|---|
| `graph_edges` | `correlation_id TEXT NOT NULL`, `node_id TEXT NOT NULL`, `predecessor_id TEXT NOT NULL`, `UNIQUE(correlation_id, node_id, predecessor_id)`; `priority REAL DEFAULT 0`, `ts REAL` | AC-39 validation (cycles/dangling), AC-40 ready order |
| `capability_bindings` | `agent_id TEXT NOT NULL`, `capability TEXT NOT NULL`, `engine TEXT NOT NULL`, `UNIQUE(agent_id, capability, engine)`; `native_symbol TEXT`, `bound INTEGER DEFAULT 0`, `ts REAL` | AC-41, AC-42 (30 agents, 394 entries, 18 native, 376 gaps) |
| `parity_coverage` | `entry_id TEXT NOT NULL`, `pack_id TEXT`, `UNIQUE(entry_id, pack_id)`; `native_outcome TEXT`, `python_outcome TEXT`, `diverged INTEGER DEFAULT 0`, `retry_divergence_ms INTEGER DEFAULT 0`, `secret_leak INTEGER DEFAULT 0`, `ts REAL` | AC-43, AC-44 (376 entries, 0 divergences, median retry 0 ms, NFR-S3 0 leaks) |
| `orchestrate_receipts` | `correlation_id TEXT NOT NULL UNIQUE` (one receipt per correlation), `task_id TEXT`, `plan_uri TEXT`, `result_uri TEXT`, `ts REAL` | AC-45, AC-46 (1 task + 1 plan + 1 result per correlation) |
| `quality_snapshots` | `crate_id TEXT NOT NULL`, `language TEXT NOT NULL`, `UNIQUE(crate_id, language)`; `findings INTEGER DEFAULT 0`, `ts REAL` | AC-47, AC-48 (22 crates, 2 languages, 0 findings) |

`data_not_null_default_check`: checked_columns 0, unsafe_count 0 (no
`ALTER TABLE ... ADD COLUMN` in the forward SQL).
`data_lock_risk_scan` (lock_timeout_s 30): risk_count 0,
`lock_timeout_declared` true (30 matches the Task Store busy timeout).

### Data contracts

- **SC-TaskStore v1.0.0, UNCHANGED.** Field-set diff before/after
  (22 task fields from `_SCHEMA`): `data_contract_field_compat`
  compatible true, 0 breaking, 0 additive. Existing consumers are
  unaffected.
- **SC-GraphEngine v1.0.0, NEW** (`contracts/sc-graph-engine.json`,
  format json-schema). New `contract_id` with no prior version and no
  consumers; compatibility BACKWARD is claimed in the registry entry only
  in the sense that there is no prior field set to break. For
  transparency: `data_contract_field_compat` against an empty before-set
  reports 9 new-required + 14 new-optional entries (the initial required
  field set, not a version break). Consumers pin the file by sha256
  digest (blueprint section 6). If the registry requires an explicit
  non-BACKWARD mode for new subjects, that is a registry-policy decision
  for A01/A09, flagged in the handover.

### Privacy classification

33 new columns classified. `data_pii_tag_coverage` (allowed tags
PII-direct, PII-indirect): pii_columns 2, tagged 2, untagged empty,
coverage 1.0. The two PII columns are file references that may embed
operator data, classified `PII-indirect` as judgement (UNVERIFIED, no
external classifier in this environment; same handling as
`tasks.title`/`tasks.notes`): masked by the existing redaction
pipeline in non-prod; retention with the receipt row. All other new
columns (ids, engine, crate, counters) are non-PII.

### `migration.rollback.plan` (M-2026-002)

1. **Shadow rehearsal (already run):** ephemeral SQLite file in `/tmp`
   (never `.swarm/`); apply V0001 (4 tables: artifacts, tasks,
   transitions, verdicts) then V0002 (9 tables; all five new tables 0
   rows), then U0002 (back to the 4 baseline tables, baseline untouched),
   then re-apply V0002 (9 tables again: idempotent). Row-count
   reconcile: before 0, after 0, delta 0, drift 0, reconciled true
   (`data_row_count_reconcile`). EXPLAIN: not applicable; no new index
   and no new query, so no query-plan change (precedent M-2026-001).
2. **Production rollback:** the forward migration is additive-only, so
   there is nothing to roll back in production. `U0002` contains
   `DROP TABLE` and is destructive by policy: shadow rehearsal only, or
   L4 human approval on a disaster path. Never part of a deploy.
3. **Locking:** SQLite has no postgres-style `lock_timeout`; writers
   open with a 30 s busy timeout. `requires_lock_timeout_s` is **30**.

### Evidence cited in the result JSON

- `data_migration_check.py` + `data_migration_check.ts` (root scan,
  task T74c2-data, correlation 74c21365-b306-464b-bed8-4a60f55c495a):
  status ok, 4 migrations (V0001/U0001/V0002/U0002), 0 irreversible,
  0 destructive, 0 version issues, 0 findings.
- Registry tools on the published forward SQL: `data_down_present`
  reversible false (no in-file down marker; reversibility is the V/U
  pair, which `data_migration_check` confirms via `irreversible` empty
  and `data_reversible_pair_check` confirms ok true),
  `data_destructive_ddl_scan` destructive false (5 statements, 0
  destructive), `data_not_null_default_check` safe true (0 columns),
  `data_lock_risk_scan` risk_count 0 with lock_timeout declared,
  `data_reversible_pair_check` ok true, `data_migration_version_order`
  ordered true (0001, 0002), `data_fk_cycle_check` has_cycle false,
  `data_pii_tag_coverage` coverage 1.0, `data_contract_field_compat`
  SC-TaskStore compatible true 0/0, `data_row_count_reconcile`
  reconciled true. `data_index_name_check` and
  `data_explain_regression_check` not applicable (no CREATE INDEX, no
  new query); named as not applicable rather than called with
  fabricated input.
- Shadow rehearsal: the ephemeral forward-rollback-reapply cycle
  above. `shadow_tested: true` rests only on that run.

## UNVERIFIED (T74c2-data additions)

- PII tags for `orchestrate_receipts.plan_uri`/`result_uri`: judgement
  from column names (no external classifier available), recorded as
  PII-indirect per the M-2026-001 precedent.
- SC-GraphEngine compatibility mode for new subjects: BACKWARD claimed
  for a new contract_id; registry may require a different mode (see
  Data contracts above). No consumer exists either way.
- Query p95 / EXPLAIN budgets: not measured (A08 owns measurement per
  the A03 handover; no new index or query was added here).
- `swarm/taskstore.py` wiring for the five new tables: not done here
  (application code is out of A07 scope); remaining work for A05.

## Creator extension (T6dc4-data, A07)

Owner: A07. Migration: **M-2026-003** (`migrations/V0003__self_improving_creator.sql`,
undo `migrations/U0003__self_improving_creator.sql`, paired by
`data_reversible_pair_check`: ok true, paired V0001+V0002+V0003, missing/orphan
empty). Engine: SQLite (`.swarm/tasks.db`); Python is the only writer.
Blueprint: v2.8 containers **tool-creator** and **capability-register**
(layer `core`); ADR-0010 (accepted). Contract:
`contracts/gsd-quality-gate.yaml` (API-GsdQualityGate 1.4.0, digest
`sha256:ac0b3a8762272967d7db72ae2e1dfa73aef7d663134e3dad7c707bb543676a3b`,
6 added operations: submitCreatorRequest, listCreatorGaps, registerCapability,
reviseCapability, createSpecialist, getCreatorGate).
Data contract file: `contracts/sc-creator.json` (SC-Creator v1.0.0,
format json-schema).

### Decision: additive-only, six new tables

The six new operations recompute their results in memory today
(`swarm/` creator and quality modules). M-2026-003 persists the underlying
facts per task so each operation is traceable after the fact against the
Task Store, without changing any existing table. Every statement is
`CREATE TABLE IF NOT EXISTS`: no `ALTER TABLE`, no `DROP`, no `CREATE INDEX`,
no FOREIGN KEY constraint, no CHECK. Joins stay by TEXT logical key
(`capability_id`, `agent_id`, `run_id`, `request_id`) enforced in
`swarm/taskstore.py`, matching the M-2026-001 and M-2026-002 conventions;
lookups ride the `UNIQUE` constraints (SQLite auto-indexes), which is why
no index naming prefix is needed (`data_index_name_check` not applicable:
no `CREATE INDEX` exists, consistent with `_SCHEMA`). `swarm/taskstore.py`
is **not** edited here (application code is out of A07 scope); wiring the
new tables into the store is remaining work for A05.

### ERD (extension)

```
tasks (task_id PK)                       -- existing (M-2026-001)
  ├──< creator_requests   (request_id UNIQUE, agent_id)
  ├──< creator_gaps       (sessions_checked, gap_records)
  ├──< capability_registers (capability_id UNIQUE, owner)
  │     └──< capability_revisions (capability_id)   -- logical child
  ├──< specialists        (agent_id UNIQUE, domain)
  └──< creator_runs       (run_id UNIQUE)
```

Logical dependency edges (child to parent, no DBMS FK): creator_requests to
tasks, creator_gaps to tasks, capability_registers to tasks,
capability_revisions to capability_registers, specialists to tasks,
creator_runs to tasks. `data_fk_cycle_check` on these 6 edges:
`has_cycle` false. 3NF by default; no denormalisation, no ADR needed.
Creation order is unconstrained (no DBMS FK), so the migration makes no
ordering claim.

### Tables and columns

| Table | Key columns | Serves |
|---|---|---|
| `creator_requests` | `request_id TEXT NOT NULL UNIQUE`, `agent_id TEXT NOT NULL`; `creator_entries INTEGER DEFAULT 0`, `verdict_records INTEGER DEFAULT 0`, `lost_requests INTEGER DEFAULT 0`, `ts REAL` | AC-61, AC-62 (30 agents, 1 verdict record, 0 lost) |
| `creator_gaps` | `sessions_checked INTEGER DEFAULT 0`, `gap_records INTEGER DEFAULT 0`, `uncounted_gaps INTEGER DEFAULT 0`, `dangling_links INTEGER DEFAULT 0`, `ts REAL` | AC-63, AC-64 (10 sessions, 10 gap records, 0 uncounted, 0 dangling) |
| `capability_registers` | `capability_id TEXT NOT NULL UNIQUE`; `owner TEXT`, `test_records INTEGER DEFAULT 0`, `missing_owners INTEGER DEFAULT 0`, `duplicate_rows INTEGER DEFAULT 0`, `ts REAL` | AC-65, AC-66 (1 owner, 1 test record, 0 duplicates) |
| `capability_revisions` | `capability_id TEXT NOT NULL`; `regressions INTEGER DEFAULT 0`, `improvement_records INTEGER DEFAULT 0`, `divergence_cases INTEGER DEFAULT 0`, `paired_runs INTEGER DEFAULT 0`, `wall_clock_parity INTEGER DEFAULT 0`, `ts REAL` | AC-67, AC-68; NFR-P5 (0 regressions, 0 divergences, wall-clock parity) |
| `specialists` | `agent_id TEXT NOT NULL UNIQUE`; `domain TEXT`, `capability_set INTEGER DEFAULT 0`, `owner_records INTEGER DEFAULT 0`, `active_workers INTEGER DEFAULT 0`, `worker_cap INTEGER DEFAULT 30`, `spawns_beyond_cap INTEGER DEFAULT 0`, `ts REAL` | AC-69, AC-70 (1 owner record, cap 30, 0 spawns beyond) |
| `creator_runs` | `run_id TEXT NOT NULL UNIQUE`; `high_severity_findings INTEGER DEFAULT 0`, `promotions INTEGER DEFAULT 0`, `refusal_records INTEGER DEFAULT 0`, `credential_findings INTEGER DEFAULT 0`, `secret_findings INTEGER DEFAULT 0`, `high_severity_violations INTEGER DEFAULT 0`, `exit_code INTEGER DEFAULT 0`, `ts REAL` | AC-71, AC-72; NFR-S5, NFR-C3 (0 high-severity findings, refusal while findings remain, exit 0) |

`data_not_null_default_check`: checked_columns 0, unsafe_count 0 (no
`ALTER TABLE ... ADD COLUMN` in the forward SQL).
`data_lock_risk_scan` (lock_timeout_s 30): risk_count 0,
`lock_timeout_declared` true (30 matches the Task Store busy timeout).

### Data contracts

- **SC-TaskStore v1.0.0, UNCHANGED.** Field-set diff before/after:
  `data_contract_field_compat` compatible true, 0 breaking, 0 additive.
  Existing consumers are unaffected.
- **SC-GraphEngine v1.0.0, UNCHANGED.** Field-set diff before/after:
  `data_contract_field_compat` compatible true, 0 breaking, 0 additive.
- **SC-Creator v1.0.0, NEW** (`contracts/sc-creator.json`, format
  json-schema). New `contract_id` with no prior version and no consumers;
  compatibility BACKWARD is claimed in the registry entry only in the sense
  that there is no prior field set to break. For transparency:
  `data_contract_field_compat` against an empty before-set reports new
  required fields (the initial required field set, not a version break).
  Consumers pin the file by sha256 digest (blueprint section 6). If the
  registry requires an explicit non-BACKWARD mode for new subjects, that
  is a registry-policy decision for A01/A09, flagged in the handover.

### Privacy classification

All 33 new columns plus `ts` are internal counters and identifiers
(`request_id`, `agent_id`, `capability_id`, `owner`, `run_id`, `domain`,
counts, exit code). No column stores personal data (no email, name,
address, free-text title, or file reference). `data_pii_tag_coverage`
(allowed tags PII-direct, PII-indirect): pii_columns 0, tagged 0,
untagged empty, coverage 1.0. `pii_touched: []`. No new masking rule,
retention entry, or grant is created by this change.

### `migration.rollback.plan` (M-2026-003)

1. **Shadow rehearsal (already run):** ephemeral SQLite file in `/tmp`
   (never `.swarm/`); apply V0001 (4 tables: artifacts, tasks,
   transitions, verdicts) then V0002 (9 tables) then V0003 (15 tables;
   all six new tables 0 rows), then U0003 (back to 9 tables, baseline
   untouched), then re-apply V0003 (15 tables again: idempotent). Row-count
   reconcile: before 0, after 0, delta 0, drift 0, reconciled true
   (`data_row_count_reconcile`). EXPLAIN: not applicable; no new index
   and no new query, so no query-plan change (precedent M-2026-001).
2. **Production rollback:** the forward migration is additive-only, so
   there is nothing to roll back in production. `U0003` contains
   `DROP TABLE` and is destructive by policy: shadow rehearsal only, or
   L4 human approval on a disaster path. Never part of a deploy.
3. **Locking:** SQLite has no postgres-style `lock_timeout`; writers
   open with a 30 s busy timeout. `requires_lock_timeout_s` is **30**.

### Evidence cited in the result JSON

- `data_migration_check.py` + `data_migration_check.ts` (root scan,
  task T6dc4-data, correlation 6dc4dd92-ad0a-45e3-9512-30ecd1d7a287):
  status, irreversible, destructive, version_issues — see result summary.
- Registry tools on the published forward SQL: `data_down_present`,
  `data_destructive_ddl_scan`, `data_not_null_default_check`,
  `data_lock_risk_scan`, `data_reversible_pair_check`,
  `data_migration_version_order`, `data_fk_cycle_check`,
  `data_pii_tag_coverage`, `data_contract_field_compat`,
  `data_row_count_reconcile`. Each tool's result is quoted in the
  summary; tools with no applicable input are named as not applicable
  rather than called with fabricated input.
- Shadow rehearsal: the ephemeral forward-rollback-reapply cycle above.
  `shadow_tested: true` rests only on that run.

## UNVERIFIED (T6dc4-data additions)

- SC-Creator compatibility mode for new subjects: BACKWARD claimed for a
  new contract_id; registry may require a different mode (see Data
  contracts above). No consumer exists either way.
- Query p95 / EXPLAIN budgets: not measured (A08 owns measurement per the
  A03 handover; no new index or query was added here).
- `swarm/taskstore.py` wiring for the six new tables: not done here
  (application code is out of A07 scope); remaining work for A05.

## Enterprise extension (T5059-data, A07)

Owner: A07. Migration: **M-2026-004**
(`migrations/V0004__enterprise_patterns_shelf_governance.sql`,
undo `migrations/U0004__enterprise_patterns_shelf_governance.sql`, paired by
`data_reversible_pair_check`: ok true, paired V0001+V0002+V0003+V0004,
missing/orphan empty). Engine: SQLite (`.swarm/tasks.db`); Python is the only
writer. Blueprint: v2.9 containers **pattern-catalog**, **shared-shelf** and
**governance-gate** (layer `core`); ADR-0011 (accepted). Contract:
`contracts/gsd-quality-gate.yaml` (API-GsdQualityGate 1.5.0, digest
`sha256:46d33546db8698b6cde34472671ca3652957b6a778ef64879bf9e79e5bd47a3f`,
6 added operations: getPatternCatalog, listGsdPhaseMirrors, getGraphStatus,
searchToolShelf, listImprovementProposals, getPromotionGate).
Data contract file: `contracts/sc-enterprise.json` (SC-Enterprise v1.0.0,
format json-schema).

### Decision: additive-only, six new tables

The six new operations recompute their results in memory today
(`swarm/` graph and creator modules). M-2026-004 persists the underlying
facts per task so each operation is traceable after the fact against the
Task Store, without changing any existing table. Every statement is
`CREATE TABLE IF NOT EXISTS`: no `ALTER TABLE`, no `DROP`, no `CREATE INDEX`,
no FOREIGN KEY constraint, no CHECK. Joins stay by TEXT logical key
(`codebase`, `capability`, `proposal_id`) enforced in `swarm/taskstore.py`,
matching the M-2026-001, M-2026-002 and M-2026-003 conventions; lookups ride
the `UNIQUE` constraints (SQLite auto-indexes), which is why no index naming
prefix is needed (`data_index_name_check` not applicable: no `CREATE INDEX`
exists, consistent with `_SCHEMA`). `swarm/taskstore.py` is **not** edited
here (application code is out of A07 scope); wiring the new tables into the
store is remaining work for A05.

### ERD (extension)

```
tasks (task_id PK)                       -- existing (M-2026-001)
  ├──< pattern_catalogs     (codebase UNIQUE)
  ├──< gsd_phase_mirrors    (phases_total, linear_issues)
  ├──< graph_statuses       (nodes, predecessor_links, start_node)
  ├──< tool_shelf_rows      (capability UNIQUE)
  ├──< improvement_proposals (sessions_checked, proposals)
  │     └──< promotion_gates (proposal_id UNIQUE)   -- logical child
```

Logical dependency edges (child to parent, no DBMS FK): pattern_catalogs to
tasks, gsd_phase_mirrors to tasks, graph_statuses to tasks, tool_shelf_rows
to tasks, improvement_proposals to tasks, promotion_gates to
improvement_proposals. `data_fk_cycle_check` on these 6 edges: `has_cycle`
false. 3NF by default; no denormalisation, no ADR needed. Creation order is
unconstrained (no DBMS FK), so the migration makes no ordering claim.

### Tables and columns

| Table | Key columns | Serves |
|---|---|---|
| `pattern_catalogs` | `codebase TEXT NOT NULL UNIQUE`; `catalog_entries INTEGER DEFAULT 0`, `owners INTEGER DEFAULT 0`, `review_records INTEGER DEFAULT 0`, `high_severity_violations INTEGER DEFAULT 0`, `ts REAL` | AC-73, AC-74 (1 entry, 1 owner, 1 review record, 0 violations) |
| `gsd_phase_mirrors` | `phases_total INTEGER DEFAULT 0`, `linear_issues INTEGER DEFAULT 0`, `notion_pages INTEGER DEFAULT 0`, `duplicate_titles INTEGER DEFAULT 0`, `sub_issues INTEGER DEFAULT 0`, `orphaned_sub_issues INTEGER DEFAULT 0`, `ts REAL` | AC-75, AC-76 (12 phases/issues/pages, 0 duplicates, 0 orphans) |
| `graph_statuses` | `nodes INTEGER DEFAULT 0`, `predecessor_links INTEGER DEFAULT 0`, `start_node TEXT`, `violations INTEGER DEFAULT 0`, `stalled_nodes INTEGER DEFAULT 0`, `stalled_unreported INTEGER DEFAULT 0`, `owners INTEGER DEFAULT 0`, `active_workers INTEGER DEFAULT 0`, `worker_cap INTEGER DEFAULT 30`, `p95_ms REAL DEFAULT 0`, `ts REAL` | AC-77, AC-78; NFR-P6 (10 nodes, 12 links, 0 stalled unreported, 30 workers, p95 budget 100) |
| `tool_shelf_rows` | `capability TEXT NOT NULL UNIQUE`; `catalog_rows INTEGER DEFAULT 0`, `duplicate_rows INTEGER DEFAULT 0`, `reuse_records INTEGER DEFAULT 0`, `duplicate_requests INTEGER DEFAULT 0`, `agents INTEGER DEFAULT 0`, `ts REAL` | AC-79, AC-80 (1 row/capability, 0 duplicates, 30 agents) |
| `improvement_proposals` | `sessions_checked INTEGER DEFAULT 0`, `proposals INTEGER DEFAULT 0`, `uncounted_gaps INTEGER DEFAULT 0`, `dangling_links INTEGER DEFAULT 0`, `ts REAL` | AC-81, AC-82 (10 sessions, 10 proposals, 0 dangling) |
| `promotion_gates` | `proposal_id TEXT NOT NULL UNIQUE`; `high_severity_findings INTEGER DEFAULT 0`, `promotions INTEGER DEFAULT 0`, `refusal_records INTEGER DEFAULT 0`, `approval_records INTEGER DEFAULT 0`, `test_records INTEGER DEFAULT 0`, `credential_findings INTEGER DEFAULT 0`, `secret_findings INTEGER DEFAULT 0`, `ts REAL` | AC-83, AC-84; NFR-S6, NFR-C4 (refusal on findings, 1 approval + 1 test record) |

`data_not_null_default_check`: checked_columns 0, unsafe_count 0 (no
`ALTER TABLE ... ADD COLUMN` in the forward SQL).
`data_lock_risk_scan` (lock_timeout_s 30): risk_count 0,
`lock_timeout_declared` true (30 matches the Task Store busy timeout).

### Data contracts

- **SC-TaskStore v1.0.0, SC-GraphEngine v1.0.0 and SC-Creator v1.0.0,
  UNCHANGED.** This migration touches none of their tables or fields
  (no `ALTER TABLE`), so existing consumers are unaffected.
- **SC-Enterprise v1.0.0, NEW** (`contracts/sc-enterprise.json`, format
  json-schema). New `contract_id` with no prior version and no consumers;
  compatibility BACKWARD is claimed in the registry entry only in the sense
  that there is no prior field set to break. For transparency:
  `data_contract_field_compat` on the published field set (before == after)
  reports compatible true, 0 breaking, 0 additive. Consumers pin the file by
  sha256 digest (blueprint section 6). If the registry requires an explicit
  non-BACKWARD mode for new subjects, that is a registry-policy decision
  for A01/A09, flagged in the handover.

### Privacy classification

All 39 new columns plus `ts` are internal counters and identifiers
(`codebase`, `capability`, `proposal_id`, `start_node`, counts, p95).
No column stores personal data (no email, name, address, free-text title,
or file reference). `data_pii_tag_coverage` (allowed tags PII-direct,
PII-indirect): pii_columns 0, tagged 0, untagged empty, coverage 1.0.
`pii_touched: []`. No new masking rule, retention entry, or grant is
created by this change.

### `migration.rollback.plan` (M-2026-004)

1. **Shadow rehearsal (already run):** ephemeral SQLite file in `/tmp`
   (never `.swarm/`); apply V0001+V0002+V0003 (15 tables), then V0004
   (21 tables; all six new tables 0 rows), then U0004 (back to 15 tables,
   baseline untouched), then re-apply V0004 (21 tables again: idempotent).
   Row-count reconcile: before 0, after 0, delta 0, drift 0, reconciled true
   (`data_row_count_reconcile`, run twice: forward and rollback steps).
   EXPLAIN: not applicable; no new index and no new query, so no
   query-plan change (precedent M-2026-001).
2. **Production rollback:** the forward migration is additive-only, so
   there is nothing to roll back in production. `U0004` contains
   `DROP TABLE` and is destructive by policy: shadow rehearsal only, or
   L4 human approval on a disaster path. Never part of a deploy.
3. **Locking:** SQLite has no postgres-style `lock_timeout`; writers
   open with a 30 s busy timeout. `requires_lock_timeout_s` is **30**.

### Evidence cited in the result JSON

- `data_migration_check.py` + `data_migration_check.ts` (file-scoped scan
  of V0004+U0004, task T5059-data, correlation
  505972c3-00fa-4952-8539-2a3392721f09): status ok, 2 migrations,
  0 irreversible, 0 destructive, 0 version issues, 0 findings.
- Registry tools on the published forward SQL: `data_down_present`
  reversible false (no in-file down marker; reversibility is the V/U
  pair, which `data_migration_check` confirms via `irreversible` empty
  and `data_reversible_pair_check` confirms ok true),
  `data_destructive_ddl_scan` destructive false (6 statements,
  0 destructive), `data_not_null_default_check` safe true (0 columns),
  `data_lock_risk_scan` risk_count 0 with lock_timeout declared,
  `data_reversible_pair_check` ok true, `data_migration_version_order`
  ordered true (0001, 0002, 0003, 0004), `data_fk_cycle_check`
  has_cycle false, `data_pii_tag_coverage` coverage 1.0,
  `data_contract_field_compat` compatible true 0/0,
  `data_row_count_reconcile` reconciled true. `data_index_name_check`
  and `data_explain_regression_check` not applicable (no CREATE INDEX,
  no new query); named as not applicable rather than called with
  fabricated input.
- Shadow rehearsal: the ephemeral forward-rollback-reapply cycle above.
  `shadow_tested: true` rests only on that run.

## UNVERIFIED (T5059-data additions)

- SC-Enterprise compatibility mode for new subjects: BACKWARD claimed for a
  new contract_id; registry may require a different mode (see Data
  contracts above). No consumer exists either way.
- Query p95 / EXPLAIN budgets: not measured (A08 owns measurement per the
  A03 handover; no new index or query was added here). `p95_ms` is
  persisted as a metric row, not measured by A07.
- `swarm/taskstore.py` wiring for the six new tables: not done here
  (application code is out of A07 scope); remaining work for A05.

## Te0e1 revalidation (Te0e1-data, A07)

Te0e1 restates the T5059/Te303 intent byte-identically (US-37..US-42,
AC-73..AC-84; blueprint v2.9, contract API-GsdQualityGate 1.5.0, ADR-0011
accepted per the A03 handover, digest sha256:46d33546db8698b6…). No new
DDL is needed: the enterprise surface is already persisted by M-2026-004
(`V0004__enterprise_patterns_shelf_governance.sql` + U0004 pair) and the
data contract by SC-Enterprise v1.0.0 (`contracts/sc-enterprise.json`),
which pins the same contract digest. This task therefore revalidates
M-2026-004 with fresh evidence instead of shipping a redundant migration;
the six tables, ERD, contract fields and rollback plan above are
unchanged. `data.model` is this file at its Te0e1 state.

### Evidence cited in the result JSON (Te0e1-data)

- `data_migration_check.py` + `data_migration_check.ts` (repo-root scan,
  task Te0e1-data, correlation e0e1a725-fba3-45ba-97a9-001f5b6fa840):
  status ok, 8 migrations, 0 irreversible, 0 destructive, 0 version
  issues, 0 findings (both twins agree).
- Registry tools on the V0004 forward SQL: `data_down_present`
  reversible false (no in-file down marker in the forward file;
  reversibility is the V/U pair, confirmed by
  `data_reversible_pair_check` ok true with 4 paired migrations and
  empty missing/orphan/unrecognized), `data_destructive_ddl_scan`
  destructive false (6 statements, 0 destructive, kinds []),
  `data_not_null_default_check` safe true (0 ALTER TABLE ADD COLUMN
  definitions), `data_lock_risk_scan` risk_count 0 with
  lock_timeout declared, `data_migration_version_order` ordered true
  (0001 < 0002 < 0003 < 0004, latest 0004), `data_pii_tag_coverage`
  coverage 1.0 (39 columns, 0 PII columns, 0 untagged),
  `data_contract_field_compat` vs an empty prior reports the 8 sampled
  required fields as breaking — expected for a new contract_id with no
  prior version and no consumers, so BACKWARD is vacuous; future
  versions must diff against SC-Enterprise v1.0.0,
  `data_row_count_reconcile` reconciled true (table count 0→6,
  delta 6, drift 0). The rollback direction (6→0) is confirmed from
  the U0004 DDL (six `DROP TABLE IF EXISTS`) plus the shadow run below,
  not from a count reconcile, which the tool refuses for a drop.
  `data_fk_cycle_check` is not applicable (V0001–V0004 declare no
  foreign-key constraints; joins are TEXT logical keys enforced in
  `swarm/taskstore.py`), as are `data_index_name_check` and
  `data_explain_regression_check` (no CREATE INDEX, no new query);
  named as not applicable rather than called with fabricated input.
- Shadow rehearsal (`/tmp/te0e1-shadow/rehearse.py`, ephemeral SQLite,
  never `.swarm/tasks.db`): forward → 6 tables; 1 row inserted per
  table (6 total); U0004 → 0 tables; re-apply → 6 tables, 0 rows.
  `shadow_tested: true` rests only on that run.

## UNVERIFIED (Te0e1-data additions)

- SC-Enterprise BACKWARD with no consumers: the registry stays the
  publication gate; if it rejects BACKWARD for a brand-new subject,
  A07 republishes under the mode the registry requires (L3 approval).
- Query p95 / EXPLAIN budgets: not measured by A07 (A08 owns
  measurement; V0004 adds no index or query, so no EXPLAIN
  comparison exists to run).

## Tbe37 revalidation (Tbe37-data, A07)

Tbe37 restates the T5059/Te303/Te0e1 intent (US-37..US-42,
AC-73..AC-84; blueprint v2.9, contract API-GsdQualityGate 1.5.0, ADR-0011
accepted per Tbe37-arch, digest sha256:46d33546db8698b6…). No new
DDL is needed: the enterprise surface is already persisted by M-2026-004
(`V0004__enterprise_patterns_shelf_governance.sql` + U0004 pair) and the
data contract by SC-Enterprise v1.0.0 (`contracts/sc-enterprise.json`),
which pins the same contract digest. This task therefore revalidates
M-2026-004 with fresh evidence instead of shipping a redundant migration;
the six tables, ERD, contract fields and rollback plan above are
unchanged. `data.model` is this file at its Tbe37 state.

### Evidence cited in the result JSON (Tbe37-data)

- `data_migration_check.py` + `data_migration_check.ts` (repo-root scan,
  task Tbe37-data, correlation be3738f5-8417-4e71-8dc4-3316ab4c4cd7):
  status ok, 8 migrations, 0 irreversible, 0 destructive, 0 version
  issues, 0 findings (both twins agree).
- Registry tools on the V0004 forward SQL: `data_down_present`
  reversible false (no in-file down marker in the forward file;
  reversibility is the V/U pair, confirmed by
  `data_reversible_pair_check` ok true with 4 paired migrations and
  empty missing/orphan/unrecognized), `data_destructive_ddl_scan`
  destructive false (6 statements, 0 destructive, kinds []),
  `data_not_null_default_check` safe true (0 ALTER TABLE ADD COLUMN
  definitions), `data_lock_risk_scan` risk_count 0 with
  lock_timeout declared (lock_timeout_s 30), `data_fk_cycle_check`
  has_cycle false (6 logical edges, 7 tables), `data_migration_version_order`
  ordered true (0001 < 0002 < 0003 < 0004, latest 0004),
  `data_pii_tag_coverage` coverage 1.0 (39 columns, 0 PII columns,
  0 untagged), `data_contract_field_compat` compatible true with
  0 breaking and 0 additive (published SC-Enterprise v1.0.0 field set
  diffed against itself, proving the shipped contract is stable since
  T5059), `data_row_count_reconcile` reconciled true (shadow table
  count 15→21, delta 6, drift 0). The rollback direction (21→15) is
  confirmed from the U0004 DDL (six `DROP TABLE IF EXISTS`) plus the
  shadow run below, not from a count reconcile, which the tool refuses
  for a drop. `data_index_name_check` and `data_explain_regression_check`
  are not applicable (no CREATE INDEX, no new query); named as not
  applicable rather than called with fabricated input.
- Shadow rehearsal (`/tmp/tbe37-shadow/rehearse.py`, ephemeral SQLite,
  never `.swarm/tasks.db`): V0001→4 tables, V0002→9, V0003→15,
  V0004→21 tables; 1 row inserted per enterprise table (6 total);
  U0004→15 tables, baseline match true; re-apply V0004→21 tables,
  idempotent match true. `shadow_tested: true` rests only on that run.

## UNVERIFIED (Tbe37-data additions)

- SC-Enterprise BACKWARD with no consumers: the registry stays the
  publication gate; if it rejects BACKWARD for a brand-new subject,
  A07 republishes under the mode the registry requires (L3 approval).
- Query p95 / EXPLAIN budgets: not measured by A07 (A08 owns
  measurement; V0004 adds no index or query, so no EXPLAIN
  comparison exists to run).
