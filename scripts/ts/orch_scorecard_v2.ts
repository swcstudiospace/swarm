try {
  const mod = await import("./passthrough.ts");
  const passthrough = (mod as { passthrough?: unknown }).passthrough;
  if (typeof passthrough !== "function") throw new Error("passthrough unavailable");
  const code: unknown = (passthrough as (s: string) => unknown)("orch_scorecard_v2");
  // Only a well-formed Unix exit status is trusted; anything else (incl. a
  // passthrough returning 0 on a non-success path shape, negative, float,
  // string, or >255) is a dependency failure, never silent success.
  if (!Number.isInteger(code) || (code as number) < 0 || (code as number) > 255) {
    const msg = JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough returned invalid exit code: ${String(code)}` } }) + "\n";
    await new Promise<void>((resolve) => { process.stderr.write(msg, () => resolve()); });
    process.exit(2);
  }
  process.exit(code as number);
} catch (_err) {
  const msg = JSON.stringify({ status: "error", error: { code: "E-DEP", message: "passthrough unavailable" } }) + "\n";
  await new Promise<void>((resolve) => { process.stderr.write(msg, () => resolve()); });
  process.exit(2);
}
