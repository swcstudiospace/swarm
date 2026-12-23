import { passthrough } from "./passthrough.ts";

// passthrough's contract (scripts/ts/passthrough.ts) is synchronous and
// returns a number always: the Python twin's exit status, or 2 when the
// spawn fails / no status is available. Forward it directly, as every
// sibling shim does.
process.exit(passthrough("orch_scorecard_v2"));
