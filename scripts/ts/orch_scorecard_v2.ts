import { passthrough } from "./passthrough.ts";
// passthrough/1 is synchronous (spawnSync, returns the child exit code),
// so there is no promise to await; a synchronous throw must still exit
// non-zero (2, passthrough's own dependency-failure code) instead of
// propagating as an unhandled exception with an incidental code.
try {
  const code = passthrough("orch_scorecard_v2");
  // A signal-killed child has no integer status: process.exit(null/undefined)
  // would coerce to 0 and turn the kill into success, so fail closed with 2.
  process.exit(Number.isInteger(code) ? code : 2);
} catch (err) {
  console.error(err);
  process.exit(2);
}
