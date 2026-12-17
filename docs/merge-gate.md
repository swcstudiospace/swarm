# Merge gate, leases and post-merge verification

Fail-closed merge mechanics for PR landing (HITL-05 safe default: the gate stays closed unless
every required input is present and green; the required-check set and Muse 5/5 definition are
read from the repository configuration and remain the HITL-05 decision).

## Inputs

| Input | Source | Fail-closed rule |
|---|---|---|
| Required checks | repository required-check set (`swarm.merge_gate.evaluate_merge_gate(required_checks=...)`) | every required name must be present, `status == "completed"`, conclusion in `success`/`neutral`/`skipped` |
| CI check list | `parse_checks(payload)` (`GET /api/checks` shape or raw list) | malformed entries raise `E-CONTRACT`; conclusion is normalised lowercase |
| Muse verdict | `parse_muse_verdict(payload, status=..., available=...)` | non-200, unavailable, non-object, missing/non-int/out-of-range score, or malformed findings -> `score=None` with `parse_error` and gate refusal |
| Unresolved blocking findings | review state | `unresolved_blocking > 0` refuses |
| OPEN blocking HITL items | `swarm.hitl_ledger.open_blocking_count` | `hitl_open_blocking > 0` refuses |
| PR state / mergeability | GitHub PR (`open`, `mergeable`) | anything else refuses |
| Flake re-runs used | recorded count | at most one recorded re-run |

## Decision

`evaluate_merge_gate(...) -> MergeDecision(allowed, reasons, flake_rerun_allowed, checks_ok, muse_ok)`.

Refusal reason strings (every failing condition contributes):

- `pr state is '<state>', not open` / `pr is not mergeable`
- `required check missing: <name>`
- `required check pending: <name> (<status>)`
- `required check failed: <name> (<conclusion>)`
- `muse verdict unavailable` / `muse verdict unparseable: <err>` / `muse score missing` /
  `muse score <n> below target <target>`
- `unresolved blocking findings: <n>`
- `hitl blocking items open: <n>`

`allowed` is true only when `reasons == []`. One flake re-run is allowed
(`flake_rerun_allowed = True`, `can_rerun_flake(decision, flake_reruns_used)` true when 0 used)
only when the sole blockers are failed conclusions on checks that ran, Muse is green, the PR is
open/mergeable, and no HITL/unresolved blockers exist.

## Lease and merge mechanics

`swarm/merge_lease.py`:

- `MergeLeaseStore(path)`: atomic JSON file (`{"version":1,"next_token":N,"leases":{...}}`).
  `acquire(pr, holder, ttl_s=600, now=...)` gives the first holder fencing token 1 and every new
  holder after expiry a strictly larger token; the same holder's renewal keeps its token. An
  active lease held by another holder raises `E-CONTRACT`.
- `release(pr, token)` refuses a stale/mismatched token (`E-CONTRACT`).
- `validate(pr, token, now=...)` is true only for the current, unexpired token.
- `prepare_merge(store, pr_number, lease_token, decision, strategy="squash", mergeable=True,
  branch_fresh=True, flake_reruns_used=0)`:
  - invalid strategy not in `{squash, merge, rebase}` -> `E-CONTRACT`
  - stale/fenced lease token -> `E-CONTRACT`
  - not mergeable / branch not fresh -> `E-POLICY`
  - `decision.flake_rerun_allowed` with 0 reruns used -> plan with `"rerun_flake": true` (no
    merge on this call); with >=1 used -> `E-POLICY` (`flake re-run already used`)
  - `decision.allowed == false` -> `E-POLICY` with the decision reasons
  - allowed -> `{"pr","strategy","fencing_token","rerun_flake":false,
    "post_merge_verify":["build","required_checks"],"revert_commit":"Revert PR #<n> merge"}`
- `verify_post_merge(plan, required_checks, checks)` re-evaluates the required checks on main:
  `{"ok": true, "action": "none"}` when all are green, else `{"ok": false, "action": "revert",
  "revert_commit": plan["revert_commit"], "reasons": [...]}`.

Example:

```python
from pathlib import Path
from swarm.merge_gate import MuseVerdict, evaluate_merge_gate, parse_checks, parse_muse_verdict
from swarm.merge_lease import MergeLeaseStore, prepare_merge, verify_post_merge

decision = evaluate_merge_gate(
    required_checks=["test", "rust", "clippy"],
    checks=parse_checks(ci_body),
    muse=parse_muse_verdict(muse_body, status=muse_status),
)
store = MergeLeaseStore(Path(".swarm/merge-leases.json"))
lease = store.acquire(161, "release-bot", ttl_s=900)
plan = prepare_merge(store, pr_number=161, lease_token=lease.fencing_token, decision=decision)
result = verify_post_merge(plan, ["test", "rust", "clippy"], parse_checks(main_checks_body))
```
