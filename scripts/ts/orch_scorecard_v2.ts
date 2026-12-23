// Never emit a thrown value verbatim: String(err) honors a hostile toString and
// an Error's message/stack can carry secrets. A fixed message only.
// The passthrough import is dynamic and inside the try: a missing/broken
// module must fail through the same fixed E-DEP line, not the runtime's
// module error/stack.
function fail(): never {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough failed" } }));
  process.exit(2);
}

try {
  const { passthrough } = await import("./passthrough.ts");
  if (typeof passthrough !== "function") {
    fail();
  }
  const code: unknown = passthrough("orch_scorecard_v2");
  if (typeof code !== "number" || !Number.isInteger(code) || code < 0 || code > 255) {
    fail();
  }
  process.exit(code);
} catch {
  fail();
}
