import { passthrough } from "./passthrough.ts";

// passthrough's contract (scripts/ts/passthrough.ts) is synchronous and
// returns a number always: the Python twin's exit status, or 2 when the
// spawn fails / no status is available. Forward it directly, as every
// sibling shim does.
try {
  process.exit(passthrough("orch_scorecard_v2"));
} catch {
  // passthrough is contractually non-throwing (returns 2 on spawn
  // failure); if that ever changes, keep the spawn-failure exit code
  // instead of an unhandled stack trace with exit 1.
  process.exit(2);
}
