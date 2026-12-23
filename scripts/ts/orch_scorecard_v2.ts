function safeMessage(err: unknown): string {
  try {
    return String(err);
  } catch {
    return "unknown error";
  }
}

(async () => {
  try {
    const { passthrough } = await import("./passthrough.ts");
    if (typeof passthrough !== "function") {
      throw new Error("passthrough unavailable");
    }
    const code = passthrough("orch_scorecard_v2");
    process.exit(Number.isInteger(code) ? code : 2);
  } catch (err) {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: safeMessage(err) } }));
    process.exit(2);
  }
})();
