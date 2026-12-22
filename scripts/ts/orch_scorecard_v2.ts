import { passthrough } from "./passthrough.ts";
// passthrough() is typed to return a number, but guard the runtime value:
// process.exit(undefined) would exit 0 and mask a missing-void twin.
const code: unknown = passthrough("orch_scorecard_v2");
process.exit(typeof code === "number" && Number.isFinite(code) ? code : 2);
