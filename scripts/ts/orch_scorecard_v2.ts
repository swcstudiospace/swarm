import { passthrough } from "./passthrough.ts";

function describe(err: unknown): string {
  if (err instanceof Error) {
    return err.message || err.name;
  }
  if (typeof err === "string") {
    return err;
  }
  if (err !== null && typeof err === "object") {
    const e = err as Record<string, unknown>;
    if (typeof e.message === "string" && e.message) {
      return e.message;
    }
    if (typeof e.code === "string" && e.code) {
      return e.code;
    }
    if (typeof e.name === "string" && e.name) {
      return e.name;
    }
    // F-53: never serialise arbitrary thrown objects (may carry tokens/env).
    try {
      const keys = Object.keys(err);
      if (keys.length > 0) {
        return `error object with keys: ${keys.join(",")}`;
      }
    } catch {
      // fall through
    }
    const ctor = (err as { constructor?: { name?: string } }).constructor?.name;
    return ctor ? `${ctor} (details unavailable)` : "unknown error";
  }
  return String(err);
}

function thrownExitCode(err: unknown): number | undefined {
  if (err === null || typeof err !== "object") {
    return undefined;
  }
  const e = err as Record<string, unknown>;
  for (const key of ["status", "exitCode", "exit_code"]) {
    const v = e[key];
    // F-52: a thrown 0 is ambiguous (e.g. HTTP-like objects) and must not
    // mask the failure as success; only non-zero codes are honoured.
    if (Number.isInteger(v) && (v as number) >= 1 && (v as number) <= 255) {
      return v as number;
    }
  }
  return undefined;
}

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2") as unknown;
  if (code === undefined || code === null) {
    process.exit(0);
  } else if (Number.isInteger(code) && (code as number) >= 0 && (code as number) <= 255) {
    process.exit(code as number);
  } else if (Number.isInteger(code)) {
    throw new Error(`passthrough returned out-of-range exit code: ${String(code)}`);
  } else {
    throw new Error(`passthrough returned non-integer exit code: ${String(code)}`);
  }
} catch (err) {
  const thrown = thrownExitCode(err);
  if (thrown !== undefined) {
    process.exit(thrown);
  }
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: describe(err) } }));
  process.exit(2);
}
