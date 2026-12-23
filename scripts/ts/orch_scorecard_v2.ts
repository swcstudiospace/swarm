import { passthrough } from "./passthrough.ts";

function safeErrorMessage(err: unknown): string {
  try {
    return String(err);
  } catch {
    try {
      return Object.prototype.toString.call(err);
    } catch {
      return "unknown error";
    }
  }
}

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  process.exit(Number.isInteger(code) ? code : 2);
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: safeErrorMessage(err) } }));
  process.exit(2);
}
