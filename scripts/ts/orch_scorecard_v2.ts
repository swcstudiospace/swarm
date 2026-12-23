import { passthrough } from "./passthrough.ts";

// Exit outside the try: the catch handles only a passthrough failure, never
// our own process.exit (and a passthrough that exits itself ends the process
// there, with no second JSON error line from this wrapper).
let code = 2;
try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const result = passthrough("orch_scorecard_v2");
  code = Number.isInteger(result) && result >= 0 && result <= 255 ? result : 2;
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: String(err) } }));
  code = 2;
}
process.exit(code);
