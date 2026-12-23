import { passthrough } from "./passthrough.ts";

// Exit outside the try: the catch handles only a passthrough failure, never
// our own process.exit (and a passthrough that exits itself ends the process
// there, with no second JSON error line from this wrapper).
function _intCode(v: unknown): number | undefined {
  const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
  return typeof n === "number" && Number.isInteger(n) && n >= 0 && n <= 255 ? n : undefined;
}
function _message(err: unknown): string {
  if (err instanceof Error) return err.message || err.name;
  if (typeof err === "string") return err;
  try {
    const s = JSON.stringify(err);
    if (s && s !== "{}") return s;
  } catch { /* fall through */ }
  const o = err as { name?: unknown; code?: unknown; message?: unknown } | null;
  const parts = [o?.name, o?.code, o?.message].filter((x) => typeof x === "string" && x);
  return parts.length ? parts.join(": ") : `${err === null ? "null" : typeof err}: ${String(err)}`;
}
let code = 2;
try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const result = passthrough("orch_scorecard_v2");
  const c = _intCode(result);
  if (c !== undefined) {
    code = c; // preserve distinct passthrough codes (e.g. 1 for usage errors)
  } else {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `passthrough returned non-exit-code result: ${_message(result)}`, result: String(result) } }));
    code = 2;
  }
} catch (err) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: _message(err) } }));
  const o = err as { status?: unknown; exitCode?: unknown; code?: unknown } | null;
  code = _intCode(o?.status) ?? _intCode(o?.exitCode) ?? _intCode(o?.code) ?? 2;
}
process.exit(code);
