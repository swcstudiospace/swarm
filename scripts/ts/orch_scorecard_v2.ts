try {
  const { passthrough } = await import("./passthrough.ts");
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  if (typeof code !== "number" || !Number.isInteger(code) || code < 0 || code > 255) {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough returned invalid exit code" } }));
    process.exit(2);
  }
  process.exit(code);
} catch {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough unavailable" } }));
  process.exit(2);
}
