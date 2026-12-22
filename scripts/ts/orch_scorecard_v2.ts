import { existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { passthrough } from "./passthrough.ts";

// F-75: verify the target exists and passthrough's return is a valid
// exit code (integer 0-255) before handing it to process.exit.
const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const target = resolve(root, "scripts", "orch_scorecard_v2.py");
if (!existsSync(target)) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `missing ${target}` } }));
  process.exit(2);
}
const code = passthrough("orch_scorecard_v2");
process.exit(Number.isInteger(code) && code >= 0 && code <= 255 ? code : 2);
