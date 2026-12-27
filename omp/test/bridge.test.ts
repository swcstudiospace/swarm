/**
 * Bridge unit/integration (D-06..D-08): real python3 children against fixture scripts in a tmp SWARM_ROOT.
 * Fixtures are written at test time; nothing is added to the repo's scripts/ or .swarm/.
 */
import { afterEach, expect, spyOn, test } from "bun:test";
import * as fs from "node:fs";
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import * as BridgeModule from "../src/bridge.ts";
import type { BridgeTimers } from "../src/bridge.ts";
import { runScript, SwarmToolError, swarmRoot, writeInputFile } from "../src/bridge.ts";
import { swarmDir } from "../src/paths.ts";
import { createSwarmExtension } from "../src/index.ts";
import { callTool, fakeCtx, fakePi, gitRepo, isolateEnv, REPO_ROOT, tmpDir } from "./helpers.ts";

isolateEnv("SWARM_DIR", "SWARM_ROOT", "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SWARM_ED25519_KEY_FILE", "PATH");

const FIXTURES: Record<string, string> = {
  fx_env: `import json, os, sys
print(json.dumps({"status": "ok", "SWARM_DIR": os.environ.get("SWARM_DIR"), "SWARM_TASK_ID": os.environ.get("SWARM_TASK_ID"),
                  "SWARM_CORRELATION_ID": os.environ.get("SWARM_CORRELATION_ID"), "cwd": os.getcwd(), "argv": sys.argv[1:],
                  "SWARM_ED25519_KEY_FILE": os.environ.get("SWARM_ED25519_KEY_FILE")}))
`,
  fx_ok: `print('{"status": "ok", "summary": "fine", "n": 1}')
`,
  fx_fail: `import sys
print('{"status": "fail", "summary": "gate failed", "findings": [1]}')
sys.exit(1)
`,
  fx_err: `import json, sys
print(json.dumps({"status": "error", "error": {"code": "E-CONTRACT", "message": "E-CONTRACT: illegal transition DONE -> CREATED for T-1"}}))
sys.exit(2)
`,
  fx_usage: `import sys
sys.stderr.write("usage: fx_usage.py [-h]\\nfx_usage.py: error: argument --brief-text: expected one argument\\n")
sys.exit(2)
`,
  fx_garbage: `print("definitely not json")
`,
  fx_137: `import os, sys
print('{"status": "ok"}')
sys.stdout.flush()
os._exit(137)
`,
  // sleeps with a sleeping grandchild; both pids go to --pids=<file>
  fx_sleep: `import json, os, subprocess, sys, time
out = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--pids="))
gc = subprocess.Popen(["sleep", "60"])
open(out + ".tmp", "w").write(json.dumps({"child": os.getpid(), "grandchild": gc.pid}))
os.replace(out + ".tmp", out)
time.sleep(60)
`,
  // exits 0 at once while a short-lived grandchild keeps stdout open
  fx_linger: `import json, os, subprocess, sys
out = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--pids="))
gc = subprocess.Popen(["sleep", "5"])
open(out + ".tmp", "w").write(json.dumps({"child": os.getpid(), "grandchild": gc.pid}))
os.replace(out + ".tmp", out)
print('{"status": "ok"}')
sys.stdout.flush()
os._exit(0)
`,
};

interface Pids {
  child: number;
  grandchild: number;
}
const spawned: number[] = [];

afterEach(() => {
  for (const pid of spawned.splice(0)) {
    try {
      process.kill(pid, "SIGKILL");
    } catch {}
  }
});

/** tmp SWARM_ROOT (scripts/orch_plan.py marker + fixtures) and tmp SWARM_DIR; returns a cwd inside a tmp git repo. */
function setup(): { root: string; cwd: string; repo: string } {
  const root = tmpDir("swarm-omp-root-");
  mkdirSync(join(root, "scripts"));
  writeFileSync(join(root, "scripts", "orch_plan.py"), "");
  for (const [name, body] of Object.entries(FIXTURES)) writeFileSync(join(root, "scripts", `${name}.py`), body);
  process.env.SWARM_ROOT = root;
  process.env.SWARM_DIR = tmpDir("swarm-omp-dir-");
  const repo = gitRepo("sub");
  return { root, cwd: join(repo, "sub"), repo };
}

function alive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/** Polls real OS process state (pid files, kill(pid, 0)); fake timers cannot drive other processes. */
async function waitFor(cond: () => boolean, ms = 5_000): Promise<boolean> {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (cond()) return true;
    await Bun.sleep(25);
  }
  return cond();
}

async function pidsFrom(file: string): Promise<Pids> {
  expect(await waitFor(() => existsSync(file))).toBe(true);
  const pids = JSON.parse(readFileSync(file, "utf8")) as Pids;
  spawned.push(pids.child, pids.grandchild);
  return pids;
}

async function expectGroupDead({ child, grandchild }: Pids): Promise<void> {
  expect(await waitFor(() => !alive(child) && !alive(grandchild))).toBe(true);
}

async function rejection(p: Promise<unknown>): Promise<SwarmToolError> {
  const err = await p.then(
    (v) => {
      throw new Error(`expected a rejection, got ${JSON.stringify(v)}`);
    },
    (e: unknown) => e,
  );
  expect(err).toBeInstanceOf(SwarmToolError);
  return err as SwarmToolError;
}

// ── env hygiene (D-06, D-08) ────────────────────────────────────────────────

test("env: absolute SWARM_DIR, stale ids stripped, --flag=value argv then --json", async () => {
  const { cwd } = setup();
  process.env.SWARM_DIR = "rel-swarm-dir";
  process.env.SWARM_TASK_ID = "T-stale";
  process.env.SWARM_CORRELATION_ID = "C-stale";
  const res = await runScript({ script: "fx_env", args: ["--root=/x", "--brief-text=--pattern"], cwd });
  expect(res.exitCode).toBe(0);
  expect(res.json.SWARM_DIR).toBe(resolve("rel-swarm-dir"));
  expect(res.swarmDir).toBe(resolve("rel-swarm-dir"));
  expect(res.json.SWARM_TASK_ID).toBeNull();
  expect(res.json.SWARM_CORRELATION_ID).toBeNull();
  expect(res.json.argv).toEqual(["--root=/x", "--brief-text=--pattern", "--json"]);
});

test("env: a relative SWARM_ED25519_KEY_FILE resolves against the session cwd, never the runtime root", async () => {
  const { cwd } = setup();
  process.env.SWARM_ED25519_KEY_FILE = "secrets/key.hex";
  const relative = await runScript({ script: "fx_env", args: [], cwd });
  expect(relative.json.SWARM_ED25519_KEY_FILE).toBe(resolve(cwd, "secrets/key.hex"));
  process.env.SWARM_ED25519_KEY_FILE = "/abs/key.hex";
  const absolute = await runScript({ script: "fx_env", args: [], cwd });
  expect(absolute.json.SWARM_ED25519_KEY_FILE).toBe("/abs/key.hex");
});

test("env: unset SWARM_DIR falls back to the git toplevel of cwd", async () => {
  const { cwd, repo } = setup();
  delete process.env.SWARM_DIR;
  const res = await runScript({ script: "fx_env", args: [], cwd });
  expect(res.json.SWARM_DIR).toBe(`${repo}/.swarm`);
});

// ── SWARM_ROOT resolution ──────────────────────────────────────────────────

test("root: env SWARM_ROOT with scripts/orch_plan.py is used as script root and child cwd", async () => {
  const { root, cwd } = setup();
  const res = await runScript({ script: "fx_env", args: [], cwd });
  expect(swarmRoot()).toBe(root);
  expect(res.json.cwd).toBe(root);
});

test("root: whitespace-only SWARM_ROOT falls back to the package root", () => {
  process.env.SWARM_ROOT = "   ";
  expect(swarmRoot()).toBe(realpathSync(REPO_ROOT));
});

test("root: SWARM_ROOT without scripts/orch_plan.py falls back to the package root", () => {
  process.env.SWARM_ROOT = tmpDir("swarm-omp-empty-");
  expect(swarmRoot()).toBe(realpathSync(REPO_ROOT));
});

/** A relocated copy of the whole omp/ package (D-09) under a tmp dir whose ../.. holds no scripts/orch_plan.py. */
function relocatedOmp(): string {
  const pkg = join(tmpDir("swarm-omp-pkg-"), "omp");
  cpSync(join(REPO_ROOT, "omp", "src"), join(pkg, "src"), { recursive: true });
  cpSync(join(REPO_ROOT, "omp", "package.json"), join(pkg, "package.json"));
  return pkg;
}

test("root: no SWARM_ROOT and no package root → E-DEP", async () => {
  const pkg = relocatedOmp();
  delete process.env.SWARM_ROOT;
  // runtime-selected path: a copy of the module whose ../.. has no scripts/orch_plan.py
  const mod = (await import(join(pkg, "src", "bridge.ts"))) as typeof BridgeModule;
  const err = await mod.runPy({ script: "orch_status", args: [], cwd: pkg }).catch((e: { code: string }) => e);
  expect(err.code).toBe("E-DEP");
});

test("root: a relocated omp/ package loads on its own and runs the runtime named by SWARM_ROOT (D-09)", async () => {
  const pkg = relocatedOmp();
  const { root, cwd } = setup();
  // runtime-selected path (the tmp copy); the whole import graph resolves inside it: no omp/src file reaches outside omp/
  const entry = (await import(join(pkg, "src", "index.ts"))) as { default: unknown };
  expect(typeof entry.default).toBe("function");
  const mod = (await import(join(pkg, "src", "bridge.ts"))) as typeof BridgeModule;
  expect(mod.swarmRoot()).toBe(root);
  const res = await mod.runScript({ script: "fx_env", args: [], cwd });
  expect(res.json.cwd).toBe(root);
  expect(res.swarmDir).toBe(process.env.SWARM_DIR);
});

// ── exit/stdout → outcome map ──────────────────────────────────────────────

test("map: exit 0 → result", async () => {
  const { cwd } = setup();
  const res = await runScript({ script: "fx_ok", args: [], cwd });
  expect(res).toMatchObject({ exitCode: 0, json: { status: "ok", n: 1 } });
});

test("map: exit 1 with status fail → returned with exitCode 1, not thrown", async () => {
  const { cwd } = setup();
  const res = await runScript({ script: "fx_fail", args: [], cwd });
  expect(res).toMatchObject({ exitCode: 1, json: { status: "fail", findings: [1] } });
});

test("map: exit 2 with JSON error → that code, message not double-prefixed", async () => {
  const { cwd } = setup();
  const err = await rejection(runScript({ script: "fx_err", args: [], cwd }));
  expect(err.code).toBe("E-CONTRACT");
  expect(err.message).toBe("E-CONTRACT: illegal transition DONE -> CREATED for T-1");
});

test("map: exit 2 with empty stdout → E-INPUT with the stderr tail", async () => {
  const { cwd } = setup();
  const err = await rejection(runScript({ script: "fx_usage", args: [], cwd }));
  expect(err.code).toBe("E-INPUT");
  expect(err.message).toContain("argument --brief-text: expected one argument");
});

test("map: non-JSON stdout → E-INTERNAL", async () => {
  const { cwd } = setup();
  const err = await rejection(runScript({ script: "fx_garbage", args: [], cwd }));
  expect(err.code).toBe("E-INTERNAL");
  expect(err.message).toContain("definitely not json");
});

test("map: unexpected exit code 137 → E-INTERNAL even with JSON stdout", async () => {
  const { cwd } = setup();
  const err = await rejection(runScript({ script: "fx_137", args: [], cwd }));
  expect(err.code).toBe("E-INTERNAL");
  expect(err.message).toContain("137");
});

test("map: spawn failure (python3 not on PATH) → E-DEP", async () => {
  const { cwd } = setup();
  process.env.PATH = tmpDir("swarm-omp-nopath-");
  const err = await rejection(runScript({ script: "fx_ok", args: [], cwd }));
  expect(err.code).toBe("E-DEP");
});

// ── cancellation (D-07) ────────────────────────────────────────────────────

test("cancel: abort kills child and grandchild, rejects E-INTERNAL cancelled", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  const ac = new AbortController();
  const p = runScript({ script: "fx_sleep", args: [`--pids=${file}`], cwd, signal: ac.signal });
  const pids = await pidsFrom(file);
  ac.abort();
  const err = await rejection(p);
  expect(err.code).toBe("E-INTERNAL");
  expect(err.message).toContain("cancelled");
  expect(err.message).toContain("swarm_status");
  await expectGroupDead(pids);
});

test("deadline: abort with a TimeoutError reason → E-TIMEOUT", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  const ac = new AbortController();
  const p = runScript({ script: "fx_sleep", args: [`--pids=${file}`], cwd, signal: ac.signal });
  const pids = await pidsFrom(file);
  ac.abort(Object.assign(new Error("Deadline exceeded"), { name: "TimeoutError" }));
  const err = await rejection(p);
  expect(err.code).toBe("E-TIMEOUT");
  await expectGroupDead(pids);
});

test("deadline: bridge timeoutMs → E-TIMEOUT and the group is dead", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  const p = runScript({ script: "fx_sleep", args: [`--pids=${file}`], cwd, timeoutMs: 3000 });
  const pids = await pidsFrom(file);
  const err = await rejection(p);
  expect(err.code).toBe("E-TIMEOUT");
  await expectGroupDead(pids);
});

test("abort after exit: a child that already exited 0 still rejects", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  const ac = new AbortController();
  let settled = false;
  const p = runScript({ script: "fx_linger", args: [`--pids=${file}`], cwd, signal: ac.signal });
  void p.then(() => (settled = true), () => (settled = true));
  const pids = await pidsFrom(file);
  expect(await waitFor(() => !alive(pids.child))).toBe(true); // exited 0; stdout still held by the grandchild
  expect(settled).toBe(false);
  ac.abort();
  const err = await rejection(p);
  expect(err.code).toBe("E-INTERNAL");
  await expectGroupDead(pids);
});

test("escalation: no SIGKILL reaches the group after a SIGTERM'd child has exited (WR-02)", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  const ac = new AbortController();
  const scheduled: FakeTimer[] = [];
  const timers: BridgeTimers = {
    setTimeout: (fn, ms) => {
      const handle = new FakeTimer(ms, fn);
      scheduled.push(handle);
      return handle;
    },
    clearTimeout: (handle) => {
      if (handle instanceof FakeTimer) handle.cleared = true;
    },
  };
  const kill = spyOn(process, "kill");
  try {
    const p = runScript({ script: "fx_sleep", args: [`--pids=${file}`], cwd, signal: ac.signal, timers });
    const pids = await pidsFrom(file);
    ac.abort();
    await rejection(p);
    await expectGroupDead(pids);
    // the escalation timer is cleared once the child has exited, so no SIGKILL can fire later; read off the timer
    // rather than by waiting out the real 3 s grace
    expect(scheduled.find((t) => t.ms === 3_000)?.cleared).toBe(true);
    const toGroup = kill.mock.calls.filter(([target]) => target === -pids.child).map(([, sig]) => sig);
    expect(toGroup).toEqual(["SIGTERM"]);
  } finally {
    kill.mockRestore();
  }
}, 10_000);

test("abort before start: rejects without spawning", async () => {
  const { cwd } = setup();
  const spawn = spyOn(Bun, "spawn");
  try {
    const err = await rejection(runScript({ script: "fx_ok", args: [], cwd, signal: AbortSignal.abort() }));
    expect(err.code).toBe("E-INTERNAL");
    expect(spawn).not.toHaveBeenCalled();
  } finally {
    spawn.mockRestore();
  }
});

test("sweep: a session's shutdown group-kills only its own in-flight children (WR-01)", async () => {
  const { cwd, root } = setup();
  // two sessions (two factory calls); each tool call runs fx_sleep through the real bridge
  const sessions = ["a", "b"].map((name) => {
    const file = join(root, `pids-${name}.json`);
    const pi = fakePi();
    createSwarmExtension({ bridge: (req) => runScript({ ...req, script: "fx_sleep", args: [`--pids=${file}`] }) })(pi.api);
    const handlers = pi.handlers.get("session_shutdown") ?? [];
    expect(handlers.length).toBe(1);
    return { file, handlers, call: callTool(pi.tool("swarm_status"), {}, fakeCtx(cwd)) };
  });
  const [a, b] = sessions;
  const pidsA = await pidsFrom(a.file);
  const pidsB = await pidsFrom(b.file);
  const kill = spyOn(process, "kill");
  try {
    a.handlers[0]({ type: "session_shutdown" }, fakeCtx(cwd));
    // the sibling's group is never signalled; checked at the kill itself, so no sleep is needed to see one
    expect(kill.mock.calls.some(([target]) => target === -pidsB.child)).toBe(false);
  } finally {
    kill.mockRestore();
  }
  expect((await rejection(a.call)).code).toBe("E-INTERNAL");
  await expectGroupDead(pidsA);
  expect(alive(pidsB.child) && alive(pidsB.grandchild)).toBe(true); // the sibling session's child is untouched
  b.handlers[0]({ type: "session_shutdown" }, fakeCtx(cwd));
  expect((await rejection(b.call)).code).toBe("E-INTERNAL");
  await expectGroupDead(pidsB);
});

test("settle: exit 0 with JSON settles within 3 s when a setsid grandchild holds stdout (OSA-03)", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  // exits 0 with a JSON result; the grandchild leaves the process group and inherits the stdout and stderr pipes
  writeFileSync(join(root, "scripts", "fx_escape.py"), `import json, os, subprocess, sys
out = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--pids="))
gc = subprocess.Popen(["sleep", "60"], start_new_session=True)
open(out + ".tmp", "w").write(json.dumps({"child": os.getpid(), "grandchild": gc.pid}))
os.replace(out + ".tmp", out)
print('{"status": "ok", "n": 7}')
sys.stdout.flush()
os._exit(0)
`);
  const t0 = Date.now();
  const p = runScript({ script: "fx_escape", args: [`--pids=${file}`], cwd, timeoutMs: 30_000 });
  const outcome = p.then((res) => ({ res }), (err: unknown) => ({ err }));
  const pids = await pidsFrom(file);
  expect(alive(pids.grandchild)).toBe(true); // still holding stdout after the script has exited
  // real-clock bound on a live child's settlement: fake timers cannot drive other processes (see waitFor)
  const budget = Math.max(0, 3_000 - (Date.now() - t0));
  const settled = await Promise.race([outcome, Bun.sleep(budget).then(() => "pending" as const)]);
  if (settled === "pending") throw new Error("runScript did not settle within 3 s of the call while a setsid grandchild held stdout");
  expect(settled).toMatchObject({ res: { exitCode: 0, json: { status: "ok", n: 7 } } });
});

/** A script that leaves a `sleep` holding its pipes, in the child's group or its own session, then runs `tail`. */
const holder = (session: boolean, tail: string) => `import json, os, subprocess, sys, time
out = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--pids="))
gc = subprocess.Popen(["sleep", "60"], start_new_session=${session ? "True" : "False"})
open(out + ".tmp", "w").write(json.dumps({"child": os.getpid(), "grandchild": gc.pid}))
os.replace(out + ".tmp", out)
${tail}
`;

test.each([["same group", false], ["its own session", true]])(
  "settle: an exit 1 verdict settles while a grandchild in %s holds the pipes",
  async (_where, session) => {
    const { cwd, root } = setup();
    const file = join(root, "pids.json");
    writeFileSync(join(root, "scripts", "fx_hold_fail.py"), holder(session, `print('{"status": "fail"}')\nsys.stdout.flush()\nos._exit(1)`));
    const p = runScript({ script: "fx_hold_fail", args: [`--pids=${file}`], cwd, timeoutMs: 30_000 });
    const pids = await pidsFrom(file);
    expect(await p).toMatchObject({ exitCode: 1, json: { status: "fail" } });
    if (!session) await expectGroupDead(pids); // a descendant still in the child's group dies with the verdict
  },
  10_000,
);

test("settle: a timed-out run rejects E-TIMEOUT while an escaped grandchild still holds the pipes", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  writeFileSync(join(root, "scripts", "fx_hold_sleep.py"), holder(true, "time.sleep(60)"));
  const outcome = rejection(runScript({ script: "fx_hold_sleep", args: [`--pids=${file}`], cwd, timeoutMs: 1_000 }));
  await pidsFrom(file);
  expect((await outcome).code).toBe("E-TIMEOUT");
}, 10_000);

// ── TS-12 / TS-13 / TS-15 / TS-20 ──────────────────────────────────────────

test.each([
  ["EPERM", true],
  ["ESRCH", false],
])("killGroup: %s from process.kill is surfaced on stderr only when it is not ESRCH", (code, surfaced) => {
  const kill = spyOn(process, "kill").mockImplementation(() => {
    throw Object.assign(new Error(`${code}: operation failed`), { code });
  });
  const stderr = spyOn(process.stderr, "write").mockImplementation(() => true);
  try {
    expect(() => BridgeModule.killGroup(4242, "SIGTERM")).not.toThrow();
    expect(kill).toHaveBeenCalledWith(-4242, "SIGTERM");
    const written = stderr.mock.calls.map(([chunk]) => String(chunk)).join("");
    expect(written.includes(code)).toBe(surfaced);
  } finally {
    kill.mockRestore();
    stderr.mockRestore();
  }
});

test("writeInputFile: a .gitignore write that fails for a reason other than EEXIST is raised", () => {
  const { cwd } = setup();
  const realWrite = fs.writeFileSync;
  const write = spyOn(fs, "writeFileSync").mockImplementation((file, data, options) => {
    if (String(file).endsWith(".gitignore")) throw Object.assign(new Error("EPERM: operation not permitted"), { code: "EPERM" });
    return realWrite(file, data, options);
  });
  try {
    expect(() => writeInputFile(cwd, "ingest", "tool-1", { ok: true })).toThrow("EPERM");
  } finally {
    write.mockRestore();
  }
});

test("writeInputFile: an existing .gitignore is kept and EEXIST is tolerated", () => {
  const { cwd } = setup();
  const first = writeInputFile(cwd, "ingest", "tool-1", { n: 1 });
  const second = writeInputFile(cwd, "ingest", "tool-2", { n: 2 });
  expect(readFileSync(join(swarmDir(cwd), ".gitignore"), "utf8")).toBe("*");
  expect(existsSync(first)).toBe(true);
  expect(JSON.parse(readFileSync(second, "utf8"))).toEqual({ n: 2 });
});

test("spawner note: the bridge scope note names every omp/src module that starts a python3 child", () => {
  const src = resolve(REPO_ROOT, "omp", "src");
  const pythonSpawn = /(?:Bun\.spawn|\bspawn)\(\s*\[?\s*"python3"/;
  const spawners = readdirSync(src).filter((f) => f.endsWith(".ts") && pythonSpawn.test(readFileSync(join(src, f), "utf8"))).sort();
  expect(spawners).toEqual(["bridge.ts", "commands.ts"]);
  const bridgeSource = readFileSync(join(src, "bridge.ts"), "utf8");
  const note = bridgeSource.slice(0, bridgeSource.indexOf("*/"));
  expect(note).toContain("commands.ts");
});

/** A timer handle from the injected seam: nothing is scheduled on the real clock; the test fires it by hand. */
class FakeTimer {
  cleared = false;
  constructor(readonly ms: number, readonly fire: () => void) {}
  unref(): this {
    return this;
  }
}

test("timers: the SIGTERM→SIGKILL grace runs on the injected timers, so escalation is observed without a real 3 s wait", async () => {
  const { cwd, root } = setup();
  const file = join(root, "pids.json");
  const ac = new AbortController();
  const scheduled: FakeTimer[] = [];
  const timers: BridgeTimers = {
    setTimeout: (fn, ms) => {
      const handle = new FakeTimer(ms, fn);
      scheduled.push(handle);
      return handle;
    },
    clearTimeout: (handle) => {
      if (handle instanceof FakeTimer) handle.cleared = true;
    },
  };
  const p = runScript({ script: "fx_sleep", args: [`--pids=${file}`], cwd, signal: ac.signal, timers });
  const outcome = p.then(() => null, (e: unknown) => e);
  const pids = await pidsFrom(file);
  const kill = spyOn(process, "kill");
  try {
    ac.abort(); // SIGTERM to the group; the escalation is armed on the injected timers
    const grace = scheduled.find((t) => t.ms === 3_000 && !t.cleared);
    expect(grace).toBeDefined();
    grace?.fire(); // escalate now instead of after the real 3 s
    expect(kill.mock.calls).toContainEqual([-pids.child, "SIGKILL"]);
    expect(await outcome).toBeInstanceOf(SwarmToolError);
    await expectGroupDead(pids);
  } finally {
    kill.mockRestore();
  }
}, 10_000);
