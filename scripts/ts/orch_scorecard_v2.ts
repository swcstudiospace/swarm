import { passthrough } from "./passthrough.ts";

// Preserve passthrough's own exit semantics (sibling wrappers do the same):
// an integer code is the Python twin's exit, a void return is success (0),
// and a typed domain exit (string status parsed as a number, or an object
// carrying a numeric exitCode/code) is honoured. Only a genuinely missing
// passthrough is a dependency failure; anything else propagates unchanged
// instead of being masked as E-DEP exit 2.
if (typeof passthrough !== "function") {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough unavailable" } }));
  process.exit(2);
}
try {
  const code: unknown = passthrough("orch_scorecard_v2");
  if (code === undefined || code === null) process.exit(0);
  if (typeof code === "number" && Number.isInteger(code)) process.exit(code);
  if (typeof code === "string" && /^-?\d+$/.test(code.trim())) process.exit(Number(code.trim()));
  if (typeof code === "object") {
    const typed = code as { exitCode?: unknown; code?: unknown };
    const typedCode = typeof typed.exitCode === "number" ? typed.exitCode : typed.code;
    if (typeof typedCode === "number" && Number.isInteger(typedCode)) process.exit(typedCode);
    if (typeof typedCode === "string" && /^-?\d+$/.test(typedCode.trim())) process.exit(Number(typedCode.trim()));
  }
  throw new TypeError(`passthrough returned an unrecognised exit value: ${String(code)}`);
} catch (err) {
  const typed = (err as { exitCode?: unknown; code?: unknown } | null)?.exitCode
    ?? (err as { code?: unknown } | null)?.code;
  if (typeof typed === "number" && Number.isInteger(typed)) process.exit(typed);
  throw err;
}
