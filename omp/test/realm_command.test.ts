/**
 * `/realm [status|up|down]`: argument parsing (bare defaults to status), one realm CLI call per
 * subcommand with the session workspace, verbatim denial output, and no model turn. The runner is
 * stubbed, so no test spawns a real realm CLI or touches a daemon.
 */
import { expect, spyOn, test } from "bun:test";
import { createSwarmExtension } from "../src/index.ts";
import { REALM_USAGE, parseRealmArgs, realmCommand, type RealmRunner } from "../src/realm_command.ts";
import { type CallLog, commandCtx, fakePi, tmpDir } from "./helpers.ts";

const STATUS_JSON = `{"snapshot":{"state":"active"}}`;

function session(run: RealmRunner) {
  const log: CallLog = [];
  const calls: Array<{ argv: string[]; cwd: string }> = [];
  const command = realmCommand({
    run: async (argv, opts) => {
      calls.push({ argv, cwd: opts.cwd });
      return run(argv, opts);
    },
  });
  return { log, calls, command };
}

const ok = (stdout: string): RealmRunner => async () => ({ exitCode: 0, stdout, stderr: "" });
const notices = (log: CallLog) => log.filter((entry) => entry.call === "notify");

test("parses bare and whitespace-only args as status, and each subcommand with surrounding whitespace", () => {
  expect(parseRealmArgs("")).toEqual({ subcommand: "status" });
  expect(parseRealmArgs("   ")).toEqual({ subcommand: "status" });
  expect(parseRealmArgs("status")).toEqual({ subcommand: "status" });
  expect(parseRealmArgs("  up  ")).toEqual({ subcommand: "up" });
  expect(parseRealmArgs("down")).toEqual({ subcommand: "down" });
});

test("refuses unknown subcommands and extra tokens with the usage", () => {
  for (const args of ["up now", "status extra", "--help", "attach", "STATUS"]) {
    const parsed = parseRealmArgs(args);
    expect("error" in parsed && parsed.error).toContain(REALM_USAGE);
  }
});

test("registers realm beside /swarm, /swarm-status, /swarm-health and /swarm-results, which stay registered", () => {
  const pi = fakePi();
  pi.load(createSwarmExtension({ bridge: async () => ({ exitCode: 0, json: {}, swarmDir: "" }) }));
  expect([...pi.commands.keys()].sort()).toEqual(["realm", "swarm", "swarm-health", "swarm-results", "swarm-status"]);
});

test.each([["", "status"], ["status", "status"], ["up", "up"], ["down", "down"]] as const)(
  "runs `realm %s` against the session workspace",
  async (args, subcommand) => {
    const cwd = tmpDir();
    const { log, calls, command } = session(ok(`${subcommand}: done`));
    await command.handler(args, commandCtx(cwd, [], { log }));
    expect(calls).toEqual([{ argv: [subcommand, "--workspace", cwd], cwd }]);
    expect(notices(log)).toEqual([{ call: "notify", message: `${subcommand}: done`, level: "info" }]);
  },
);

test("shows status JSON verbatim", async () => {
  const { log, command } = session(ok(STATUS_JSON));
  await command.handler("", commandCtx(tmpDir(), [], { log }));
  expect(notices(log)).toEqual([{ call: "notify", message: STATUS_JSON, level: "info" }]);
});

test("shows a denial verbatim, never reinterpreted", async () => {
  const denial = "POLICY_DENIED: capability token missing for realm.up";
  const { log, calls, command } = session(async () => ({ exitCode: 2, stdout: "", stderr: `${denial}\n` }));
  await command.handler("up", commandCtx(tmpDir(), [], { log }));
  expect(calls).toHaveLength(1);
  expect(notices(log)).toEqual([
    { call: "notify", message: `/realm up: realm exit 2: ${denial}`, level: "error" },
  ]);
});

test("a usage error never reaches the runner", async () => {
  const { log, calls, command } = session(ok("unreachable"));
  await command.handler("attach", commandCtx(tmpDir(), [], { log }));
  expect(calls).toEqual([]);
  expect(notices(log)).toMatchObject([{ level: "warning", message: expect.stringContaining(REALM_USAGE) }]);
});

test("reports a spawn failure as an error notice, never a throw", async () => {
  const { log, command } = session(async () => {
    throw new Error("spawn realm ENOENT");
  });
  await command.handler("status", commandCtx(tmpDir(), [], { log }));
  expect(notices(log)).toEqual([{ call: "notify", message: "/realm: spawn realm ENOENT", level: "error" }]);
});

test("without a UI the result goes to stderr, never stdout", async () => {
  const { command } = session(ok(STATUS_JSON));
  const out: string[] = [];
  const err: string[] = [];
  const outSpy = spyOn(process.stdout, "write").mockImplementation((chunk) => (out.push(String(chunk)), true));
  const errSpy = spyOn(process.stderr, "write").mockImplementation((chunk) => (err.push(String(chunk)), true));
  try {
    await command.handler("", commandCtx(tmpDir(), [], { hasUI: false }));
  } finally {
    outSpy.mockRestore();
    errSpy.mockRestore();
  }
  expect(out).toEqual([]);
  expect(err).toEqual([`[/realm] ${STATUS_JSON}\n`]);
});

test("registration starts no model turn and performs no runtime action", () => {
  const pi = fakePi();
  pi.load(createSwarmExtension({ bridge: async () => ({ exitCode: 0, json: {}, swarmDir: "" }) }));
  expect(pi.actionCalls).toEqual([]);
  expect(pi.command("realm").description).toContain("Realm");
});
