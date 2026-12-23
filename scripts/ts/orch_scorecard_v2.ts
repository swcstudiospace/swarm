import { passthrough } from "./passthrough.ts";

// passthrough.ts contract: returns a number (2 on spawn error / null status).
function fail(message: string): never {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
  process.exit(2);
}

try {
  if (typeof passthrough !== "function") fail("passthrough unavailable");
  const code: unknown = passthrough("orch_scorecard_v2");
  if (!Number.isInteger(code) || (code as number) < 0 || (code as number) > 255) {
    fail("passthrough returned an invalid exit code");
  }
  process.exit(code as number);
} catch (err) {
  // No String(err): a non-Error/stack can leak paths; message only for Errors.
  fail(err instanceof Error ? err.message : "passthrough failed");
}
