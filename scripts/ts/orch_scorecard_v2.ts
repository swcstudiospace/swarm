import { passthrough } from "./passthrough.ts";

if (typeof passthrough !== "function") {
  console.error(JSON.stringify({ status: "unavailable", error: { code: "E-DEP-UNAVAILABLE", message: "passthrough unavailable" } }));
  process.exit(3);
}
try {
  const code = passthrough("orch_scorecard_v2");
  process.exit(Number.isInteger(code) ? code : 2);
} catch (err) {
  const message = err instanceof Error ? err.message : String(err);
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
  process.exit(2);
}
