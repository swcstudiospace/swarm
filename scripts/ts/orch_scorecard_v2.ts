import { passthrough } from "./passthrough.ts";

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  process.exit(Number.isInteger(code) && code >= 0 && code <= 255 ? code : 2);
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: String(err) } }));
  process.exit(2);
}
