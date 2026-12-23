import { passthrough } from "./passthrough.ts";

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  // passthrough is typed number, but tolerate a void/undefined success
  // convention (exit 0) instead of masking a successful run as E-DEP.
  process.exit(code === undefined || code === null ? 0 : Number.isInteger(code) ? code : 2);
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: String(err) } }));
  process.exit(2);
}
