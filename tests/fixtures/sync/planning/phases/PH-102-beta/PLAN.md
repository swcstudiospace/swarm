# PH-102 PLAN — Beta sync

## Units
1. **Content fingerprints** — Hash each phase intent title and body deterministically.
2. **Conflict detection** — Mark a record CONFLICT when remote content differs from the synced base.
3. **Resilient write** — Route writes through the circuit breaker and bulkhead and keep pending records.
