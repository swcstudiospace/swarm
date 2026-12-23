import { passthrough } from "./passthrough.ts";

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  process.exit(Number.isInteger(code) ? code : 2);
} catch (err) {
  const message = err instanceof Error ? err.message.split("\n")[0] : "passthrough failed";
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
  process.exit(2);
}
