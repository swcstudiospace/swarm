import { passthrough } from "./passthrough.ts";

let exitCode = 2;
try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = await passthrough("orch_scorecard_v2");
  exitCode = Number.isInteger(code) ? code : 2;
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: String(err) } }));
  exitCode = 2;
}
process.exit(exitCode);
