try {
  const { passthrough } = await import("./passthrough.ts");
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  process.exit(Number.isInteger(code) && code >= 0 && code <= 255 ? code : 2);
} catch (err) {
  let message: string;
  try {
    message = String(err);
  } catch {
    message = "unknown error";
  }
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
  process.exit(2);
}
