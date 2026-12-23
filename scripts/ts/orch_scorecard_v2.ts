try {
  const mod = await import("./passthrough.ts");
  const passthrough = (mod as { passthrough?: unknown }).passthrough;
  if (typeof passthrough !== "function") throw new Error("passthrough unavailable");
  const raw: unknown = (passthrough as (s: string) => unknown)("orch_scorecard_v2");
  // Accept a bare exit code or a result object; a 0 code is trusted only
  // when the shape does not report failure (status/error). Range alone
  // is not success: {status:"error",code:0} must never silently succeed.
  let code: unknown = raw;
  let failed_shape = false;
  if (raw !== null && typeof raw === "object") {
    const o = raw as Record<string, unknown>;
    code = o.code ?? o.exitCode ?? o.statusCode;
    const st = typeof o.status === "string" ? o.status.toLowerCase() : "";
    failed_shape = st === "error" || st === "failed" || st === "failure" || "error" in o && o.error != null;
    if (failed_shape && code === 0) code = 2;
    if (!failed_shape && typeof o.ok === "boolean" && !o.ok) code = 2;
  }
  if (!Number.isInteger(code) || (code as number) < 0 || (code as number) > 255) {
    const msg = JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough returned invalid exit code: ${String(code)}` } }) + "\n";
    await new Promise<void>((resolve) => { process.stderr.write(msg, () => resolve()); });
    process.exit(2);
  }
  process.exit(code as number);
} catch (_err) {
  const detail = _err instanceof Error ? _err.message.replace(/[\x00-\x1f]/g, " ").slice(0, 200) : String(_err).slice(0, 200);
  const msg = JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough unavailable: ${detail}` } }) + "\n";
  await new Promise<void>((resolve) => { process.stderr.write(msg, () => resolve()); });
  process.exit(2);
}
