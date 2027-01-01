#!/usr/bin/env bun
/** Pass-through to scripts/orch_from_graph.py — the plan is built in Python.

passthrough runs Python in this process's cwd, as a direct python3 call would, so a relative
path already names the same file. The join below keeps that explicit. It does not call
path.resolve: that collapses ".." before Python follows a symlink, so
`/ws/link/../summary.json` (link → /other/child) would read /ws/summary.json instead of
/other/summary.json, and `--out=` would become the cwd.

Absolute paths and empty values are left unchanged.

AgentScript resolves `--root` and a relative `SWARM_DIR` from the cwd. A missing `--root`
becomes the caller cwd, so events land in the caller's workspace.
*/
import { passthrough } from "./passthrough.ts";
import { walkIndex } from "../../omp/src/continuum.ts";

const FILE_FLAGS = new Set(["--summary", "--out"]);

function joinCaller(cwd: string, value: string): string {
  if (value === "" || value.startsWith("/")) return value;
  const base = cwd === "/" ? "" : cwd.replace(/\/+$/, "");
  return `${base}/${value}`;
}

function pinRoot(value: string, cwd: string): string {
  if (value === "") return cwd;
  return joinCaller(cwd, value);
}

function absolutize(argv: string[], cwd: string): string[] {
  const dir = process.env.SWARM_DIR;
  if (dir && !dir.startsWith("/")) process.env.SWARM_DIR = joinCaller(cwd, dir);

  const out: string[] = [];
  let sawRoot = false;
  walkIndex(0, argv.length, (i) => {
    const arg = argv[i];
    const eq = arg.indexOf("=");
    const flag = eq === -1 ? arg : arg.slice(0, eq);
    if (FILE_FLAGS.has(flag) && eq !== -1) {
      out.push(`${flag}=${joinCaller(cwd, arg.slice(eq + 1))}`);
      return i + 1;
    }
    if (flag === "--root" && eq !== -1) {
      sawRoot = true;
      out.push(`--root=${pinRoot(arg.slice(eq + 1), cwd)}`);
      return i + 1;
    }
    const next = argv[i + 1];
    if (FILE_FLAGS.has(arg) && next !== undefined && !next.startsWith("-")) {
      out.push(arg, joinCaller(cwd, next));
      return i + 2;
    }
    if (arg === "--root" && next !== undefined && !next.startsWith("-")) {
      sawRoot = true;
      out.push(arg, pinRoot(next, cwd));
      return i + 2;
    }
    out.push(arg);
    return i + 1;
  });
  if (!sawRoot) out.push("--root", cwd);
  return out;
}

process.exit(passthrough("orch_from_graph", absolutize(process.argv.slice(2), process.cwd())));
