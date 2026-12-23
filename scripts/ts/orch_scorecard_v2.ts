let passthrough: unknown;
try {
  ({ passthrough } = await import("./passthrough.ts"));
} catch {
  console.error(JSON.stringify({ status: "unavailable", error: { code: "E-DEP-UNAVAILABLE", message: "passthrough unavailable" } }));
  process.exit(3);
}
if (typeof passthrough !== "function") {
  console.error(JSON.stringify({ status: "unavailable", error: { code: "E-DEP-UNAVAILABLE", message: "passthrough unavailable" } }));
  process.exit(3);
}
let exitCode = 2;
try {
  const code: unknown = (passthrough as (stem: string) => unknown)("orch_scorecard_v2");
  if (typeof code === "number" && Number.isInteger(code) && code >= 0 && code <= 255) {
    exitCode = code;
  } else {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough returned invalid exit code: ${typeof code}` } }));
  }
} catch {
  // Fixed message: an exception message/stack may leak secrets.
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough failed" } }));
}
process.exit(exitCode);
