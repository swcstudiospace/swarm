import { passthrough } from "./passthrough.ts";

// Only a valid process exit code may reach process.exit: an out-of-range
// integer would be truncated/wrapped by the OS, silently masking failure.
function validExitCode(value: unknown): number {
  return Number.isInteger(value) && (value as number) >= 0 && (value as number) <= 255
    ? (value as number)
    : 2;
}

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  process.exit(validExitCode(code));
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: String(err) } }));
  // Preserve a thrown object's intended exit code (incl. a 0 success path)
  // when it carries one; anything else fails closed as 2.
  const carrier = err !== null && typeof err === "object" ? err as Record<string, unknown> : null;
  const intended = carrier ? (carrier.exitCode ?? carrier.exit_code ?? carrier.status) : undefined;
  process.exit(validExitCode(intended));
}
