import { passthrough } from "./passthrough.ts";

try {
  if (typeof passthrough !== "function") {
    throw new Error("passthrough unavailable");
  }
  const code = passthrough("orch_scorecard_v2");
  process.exit(Number.isInteger(code) ? code : 2);
} catch (err) {
  let message: string;
  if (err instanceof Error) {
    message = err.message || err.name;
  } else if (err !== null && typeof err === "object") {
    try {
      message = JSON.stringify(err) ?? String(err);
    } catch {
      message = String(err);
    }
  } else {
    message = String(err);
  }
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message } }));
  process.exit(2);
}
