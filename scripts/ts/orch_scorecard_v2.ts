async function main(): Promise<void> {
  const { passthrough } = await import("./passthrough.ts");
  if (typeof passthrough !== "function" || passthrough.length < 1 || passthrough.length > 2) {
    throw new Error("passthrough unavailable: expected passthrough(stem, argv?)");
  }
  const code = passthrough("orch_scorecard_v2");
  if (typeof code !== "number" || !Number.isInteger(code) || code < 0 || code > 255) {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough returned invalid exit code: ${String(code)}` } }));
    process.exit(3);
  }
  process.exit(code);
}

main().catch((error: unknown) => {
  const detail = error instanceof Error ? `${error.name}: ${error.message}` : String(error);
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough unavailable: ${detail}` } }));
  process.exit(2);
});
