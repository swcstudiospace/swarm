import { passthrough } from "./passthrough.ts";

// Preserve passthrough's own exit semantics (sibling wrappers do the same):
// an in-range integer code is the Python twin's exit, a void return is
// success (0), and a typed domain exit (string status parsed as a number,
// or an object carrying a numeric/string exitCode/code) is honoured.
// Only a genuinely missing passthrough is a dependency failure; anything
// else propagates unchanged instead of being masked as E-DEP exit 2.

// Valid process exit codes are 0..255; anything outside would overflow or
// truncate in process.exit (e.g. '999999'), so out-of-range is unrecognised.
function validExitCode(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isInteger(value) && value >= 0 && value <= 255 ? value : null;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!/^-?\d+$/.test(trimmed)) return null;
    const parsed = Number(trimmed);
    return Number.isInteger(parsed) && parsed >= 0 && parsed <= 255 ? parsed : null;
  }
  return null;
}

// Read exitCode/code without invoking userland conversion: property access
// is guarded (a throwing getter/toString must not escape this helper), and
// objects are never stringified here.
function typedExitCode(value: unknown): number | null {
  const direct = validExitCode(value);
  if (direct !== null) return direct;
  if (typeof value !== "object" || value === null) return null;
  try {
    const typed = value as { exitCode?: unknown; code?: unknown };
    const fromExitCode = validExitCode(typed.exitCode);
    if (fromExitCode !== null) return fromExitCode;
    return validExitCode(typed.code);
  } catch {
    return null;
  }
}

if (typeof passthrough !== "function") {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough unavailable" } }));
  process.exit(2);
}
try {
  const code: unknown = await passthrough("orch_scorecard_v2");
  if (code === undefined || code === null) process.exit(0);
  const exitCode = typedExitCode(code);
  if (exitCode !== null) process.exit(exitCode);
  // Never interpolate the value: String() on a hostile/circular object can throw.
  throw new TypeError(`passthrough returned an unrecognised exit value of type ${typeof code}`);
} catch (err) {
  const exitCode = typedExitCode(err);
  if (exitCode !== null) process.exit(exitCode);
  throw err;
}
