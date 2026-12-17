# Degradation matrix

What stays up and what fails closed under each failure mode. Defaults are fail-closed for side-effecting
paths and fail-open for observations (triggers).

| Scenario | What stays up | What fails closed | Operator action |
|---|---|---|---|
| NIF crash (panic in a NIF entry) | Rust `gsd-server`, Python scheduler, Phoenix restarts under supervisor | The NIF call returns a tagged error; Phoenix does not call the BEAM aborting path | RB-NIF-CRASH; restart Phoenix, verify `/health` |
| Scheduler down (`swarm_run.py` dead) | `gsd-server` HTTP routes, Phoenix control plane | No new dispatches; tasks stay `PLANNED`/`READY` | RB-SCHEDULER; restart runner (stranded rows recovered to FAILED) |
| Python bridge down (`swarm._native` unimportable) | `GSD_ENGINE=python` oracle path | `GSD_ENGINE=rust` fails closed with E-DEP before any claim | RB-PY-BRIDGE; rebuild extension |
| Idempotency store unavailable/corrupt | Other scheduler paths | `IdempotencyStore` raises E-INTERNAL at open; missing key on side-effecting call is E-INPUT | RB-IDEMPOTENCY; restore back up, never delete silently |
| Breaker store unavailable/corrupt | In-memory breakers work | `BreakerStore::load` returns InvalidData; restore fails closed instead of resetting | RB-BREAKER-DURABILITY; restore the file |
| Open circuit (dependency failure) | Other dependencies and projects | Requests for that project/dependency answer 503 + `Retry-After` / E-CIRCUIT | RB-OPEN-CIRCUIT; wait cooldown or reset after fix |
| Project isolation breach attempt (bad name / cross-project read) | Other projects | Invalid names 400; unknown project 404; reads never create pools; max_projects cap 429 | RB-ISOLATION; audit project ids |
| HITL blocked (open blocking item) | Independent phases | `gate()` raises `HitlBlockedError` E-POLICY naming open ids; never auto-resolves | RB-HITL; answer via `answer()` |
| Omp no control plane (Phoenix down / unset URL) | omp session, hooks, `/swarm` | Trigger skips (`{ok:true, skipped:true}`) — fail-open, no local fallback | RB-OMP-NOCONTROLPLANE; start Phoenix or leave off |
| gsd-server down (delegation on) | Local scheduler still available with `SWARM_SCHEDULER_DELEGATE=off` | Delegated start fails closed E-DEP (`check_ready`); mid-run capacity refusals skip tasks (`delegate:E-CAPACITY`) | RB-GSD-SERVER-DOWN; start server or turn delegation off |
| Phoenix down | Rust server, Python scheduler | Phoenix HTTP routes E-DEP; Phoenix clients raise E-DEP; omp trigger ignores | RB-PHOENIX-DOWN; restart Phoenix |
| Readiness degraded (any project breaker open) | Liveness `/health` 200; existing work drains | `/ready` 503 `degraded: true`; `ServerDelegate.check_ready` refuses new delegated runs | RB-DEGRADED-READINESS; resolve circuits then `/ready` 200 |
