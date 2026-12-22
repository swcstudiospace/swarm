/**
 * orch_scorecard_v2 entry point: passthrough to the Python twin
 * `scripts/orch_scorecard_v2.py` (AgentScript "A01", stem
 * "orch_scorecard_v2"), computed by swarm/scorecard_v2.py. Local
 * validation here: the Python twin must exist beside this shim's
 * checkout before spawning; argv is forwarded unchanged (the Python
 * script owns --workspace/--milestone/--out-dir/--graph validation).
 */
import { existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { passthrough } from "./passthrough.ts";

const STEM = "orch_scorecard_v2";
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const PY_TWIN = resolve(ROOT, "scripts", `${STEM}.py`);
if (!existsSync(PY_TWIN)) {
  console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: `orch_scorecard_v2: Python twin missing: ${PY_TWIN}` } }));
  process.exit(2);
}
process.exit(passthrough(STEM));
