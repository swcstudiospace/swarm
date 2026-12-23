import { passthrough } from "./passthrough.ts";

let exitCode = 2;
try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  // passthrough defaults argv to process.argv.slice(2): the twin's
  // flags/exit code match running the Python target directly.
  const code = await passthrough("orch_scorecard_v2");
  exitCode = Number.isInteger(code) ? code : 2;
} catch (err) {
  let message = "unknown error";
  try {
    message = err instanceof Error ? err.message : String(err);
  } catch {
    message = "unknown error";
  }
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
  exitCode = 2;
}
process.exit(exitCode);
