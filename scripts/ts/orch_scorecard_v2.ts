/**
 * orch_scorecard_v2 entry point: passthrough to the Python twin
 * `scripts/orch_scorecard_v2.py` (AgentScript "A01", stem
 * "orch_scorecard_v2"), computed by swarm/scorecard_v2.py.
 *
 * Local fail-closed checks before spawning:
 * - argv is validated against the twin's known flags (value flags
 *   consume one value, `--flag=value` is accepted; unknown flags and
 *   positionals are refused with E-INPUT, exit 2);
 * - the twin must resolve (realpath, no symlink escape) to exactly
 *   ROOT/scripts/orch_scorecard_v2.py and is opened O_NOFOLLOW; the
 *   child is spawned from the opened fd (/dev/fd/N, POSIX, passed
 *   through stdio so it is inherited) so a swap between check and
 *   spawn cannot substitute another script. Where /dev/fd is
 *   unavailable this fails closed instead of spawning by pathname.
 */
import { spawnSync } from "node:child_process";
import { closeSync, existsSync, fstatSync, openSync, realpathSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const STEM = "orch_scorecard_v2";
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const PY_TWIN = resolve(ROOT, "scripts", `${STEM}.py`);

function fail(code: string, message: string): never {
  console.error(JSON.stringify({ status: "error", error: { code, message } }));
  process.exit(2);
}

const VALUE_FLAGS = new Set(["--workspace", "--milestone", "--programme", "--out-dir", "--graph", "--tree-hash", "--ci-verdict-hash", "--root"]);
const BOOL_FLAGS = new Set(["--json", "--dry-run", "--help", "-h"]);
const argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) {
  const arg = argv[i];
  const eq = arg.indexOf("=");
  const flag = eq >= 0 ? arg.slice(0, eq) : arg;
  if (BOOL_FLAGS.has(flag)) {
    if (eq >= 0) fail("E-INPUT", `orch_scorecard_v2: flag ${flag} takes no value`);
  } else if (VALUE_FLAGS.has(flag)) {
    if (eq < 0) {
      if (i + 1 >= argv.length || argv[i + 1].startsWith("-")) fail("E-INPUT", `orch_scorecard_v2: flag ${flag} requires a value`);
      i++;
    }
  } else {
    fail("E-INPUT", `orch_scorecard_v2: unknown argument ${JSON.stringify(arg)}`);
  }
}

if (!existsSync(PY_TWIN)) {
  fail("E-DEP", `orch_scorecard_v2: Python twin missing: ${PY_TWIN}`);
}
let realTwin: string;
try {
  realTwin = realpathSync(PY_TWIN);
} catch {
  fail("E-DEP", `orch_scorecard_v2: Python twin missing: ${PY_TWIN}`);
}
if (realTwin !== resolve(realpathSync(resolve(ROOT, "scripts")), `${STEM}.py`)) {
  fail("E-POLICY", `orch_scorecard_v2: Python twin escapes the checkout: ${realTwin}`);
}
let fd: number;
try {
  fd = openSync(realTwin, "rs"); // O_RDONLY|O_NOFOLLOW: refuse a symlink twin
} catch {
  fail("E-POLICY", `orch_scorecard_v2: Python twin is not a regular file: ${realTwin}`);
}
if (!fstatSync(fd).isFile()) {
  closeSync(fd);
  fail("E-POLICY", `orch_scorecard_v2: Python twin is not a regular file: ${realTwin}`);
}
const fdPath = `/dev/fd/${fd}`;
if (!existsSync(fdPath)) {
  closeSync(fd);
  fail("E-POLICY", `orch_scorecard_v2: /dev/fd unavailable for checked twin: ${fdPath}`);
}
const env = { ...process.env, PYTHONPATH: [ROOT, process.env.PYTHONPATH ?? ""].filter(Boolean).join(":") };
const r = spawnSync("python3", [fdPath, ...argv], { cwd: process.cwd(), stdio: ["inherit", "inherit", "inherit", fd], env });
closeSync(fd);
if (r.error) {
  fail("E-DEP", `orch_scorecard_v2: failed to spawn Python twin: ${String(r.error)}`);
}
process.exit(r.status ?? 2);
