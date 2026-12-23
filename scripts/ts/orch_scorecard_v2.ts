import { passthrough } from "./passthrough.ts";

if (typeof passthrough !== "function") {
  console.error(JSON.stringify({ status: "unavailable", error: { code: "E-DEP-UNAVAILABLE", message: "passthrough unavailable" } }));
  process.exit(3);
}
let exitCode = 2;
try {
  const code: unknown = passthrough("orch_scorecard_v2");
  if (typeof code === "number" && Number.isInteger(code) && code >= 0 && code <= 255) {
    exitCode = code;
  } else {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough returned invalid exit code: ${typeof code}` } }));
  }
} catch (err) {
  let message: string;
  if (err instanceof Error) message = err.message;
  else {
    try { message = String(err); } catch { message = "non-Error thrown"; }
  }
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
}
process.exit(exitCode);
