/** Real tools -> bridge -> gate scripts -> canonical Task Store, with a distinct source worktree. */
import { beforeEach, expect, test } from "bun:test";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { runPy } from "../src/bridge.ts";
import { buildTools, type SwarmTool } from "../src/tools.ts";
import type { ExtensionContext } from "../src/omp-api.ts";
import { agentCtx, callTool, ephemeralSigningKey, fakeCtx, gitRepo, isolateEnv, REPO_ROOT, runPython, tmpDir } from "./helpers.ts";

isolateEnv("SWARM_DIR", "SWARM_ROOT", "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SWARM_AGENT_SESSION", "SWARM_AGENT",
  "SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE", "SWARM_ALLOW_INSECURE_DEV_KEY", "SWARM_REQUIRE_KEY",
  "HOME", "XDG_CONFIG_HOME", "SWARM_GSD_STATE_FILE", "SWARM_CLAUDE_STATE_DIR", "GSD_ENGINE", "SWARM_PURE_PYTHON");
let fixtureSigningKey = "";
beforeEach(() => {
  fixtureSigningKey = ephemeralSigningKey();
  process.env.SWARM_SIGNING_KEY = fixtureSigningKey;
  for (const key of ["SWARM_DIR", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE", "SWARM_ALLOW_INSECURE_DEV_KEY",
    "SWARM_REQUIRE_KEY", "SWARM_AGENT_SESSION", "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SWARM_AGENT"]) delete process.env[key];
  process.env.HOME = tmpDir("swarm-source-home-");
  process.env.XDG_CONFIG_HOME = tmpDir("swarm-source-config-");
  process.env.SWARM_GSD_STATE_FILE = "";
  process.env.SWARM_CLAUDE_STATE_DIR = tmpDir("swarm-source-claude-");
  process.env.SWARM_ROOT = REPO_ROOT;
  process.env.GSD_ENGINE = "python";
  process.env.SWARM_PURE_PYTHON = "1";
});

function git(root: string, ...args: string[]): string {
  const result = Bun.spawnSync(["git", "-C", root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", ...args],
    { stdout: "pipe", stderr: "pipe" });
  if (result.exitCode !== 0) throw new Error(`fixture git failed: ${result.stderr.toString()}`);
  return result.stdout.toString().trim();
}

interface SourceFixture {
  owner: string;
  source: string;
  head: string;
  tool(name: string): SwarmTool;
  ctx: ExtensionContext;
}

async function fixture(testBody = "    assert True\n", planned = true): Promise<SourceFixture> {
  const owner = gitRepo();
  writeFileSync(join(owner, ".gitignore"), ".swarm/\n__pycache__/\n.pytest_cache/\n");
  writeFileSync(join(owner, "pytest.ini"), "[pytest]\n");
  writeFileSync(join(owner, "test_source.py"), "def test_source():\n    assert False, 'owner checkout must not be scanned'\n");
  git(owner, "add", ".gitignore", "pytest.ini", "test_source.py");
  git(owner, "commit", "-qm", "owner fixture");
  const source = join(tmpDir("swarm-source-parent-"), "reviewed");
  git(owner, "worktree", "add", "--detach", source, "HEAD");
  writeFileSync(join(source, "test_source.py"), `def test_source():\n${testBody}`);
  git(source, "add", "test_source.py");
  git(source, "commit", "-qm", "reviewed fixture");
  const head = git(source, "rev-parse", "HEAD");
  const tools = buildTools(runPy);
  const tool = (name: string) => tools.find((entry) => entry.name === name)!;
  const ctx = fakeCtx(owner);
  if (planned) {
    await callTool(tool("swarm_plan"), { brief: "repair source binding", pattern: "hotfix", risk_class: "low",
      prefix: "S", correlation_id: "source-case" }, ctx);
  }
  return { owner, source, head, tool, ctx };
}

async function lease(f: SourceFixture, id: string) {
  for (const state of ["CLAIMED", "IN_PROGRESS"]) {
    await callTool(f.tool("swarm_transition"), { task_id: id, state, reason: "fixture lease" }, f.ctx);
  }
}

function history(owner: string) {
  const result = runPython("orch_status.py", [`--root=${owner}`, "--history=S-patch"], {});
  expect(result.code, result.stderr).toBe(0);
  return result.json.verdicts as Record<string, { verdict: string; envelope_json: string }>;
}

test.each([
  ["quality", "S-qa", "a08-qa"], ["review", "S-rev", "a09-reviewer"], ["security", "S-sec", "a10-security"],
])("%s signs the reviewed source and records nonempty findings only in the canonical owner store", async (gate, taskId, agent) => {
  const f = await fixture();
  await lease(f, taskId);
  // Deliberately dirty owner and a decoy source-local store: neither may become the source/state authority.
  writeFileSync(join(f.owner, "owner-only.txt"), "not a gate input\n");
  mkdirSync(join(f.source, ".swarm"));
  writeFileSync(join(f.source, ".swarm", "tasks.db"), "decoy, not a Task Store");
  const finding = { id: "SEM-1", severity: "major", kind: "semantic", summary: "durable recovery must retain ownership",
    evidence: "src/service.py:17\nlate write failed", location: "src/service.py:17", ac_ref: "AC-2", owner_suggestion: "A05" };
  const result = await callTool(f.tool("swarm_gate"), { gate, task_id: taskId, correlation_id: "source-case",
    source_root: f.source, expected_head: f.head, per_target_findings_json: JSON.stringify({ "S-patch": [finding] }) },
  agentCtx(f.owner, agent));
  const details = result.details as { recorded: string[]; executed?: Array<{ passed: number; failed: number }>;
    envelope: { payload: { source_binding: unknown } } };
  expect(details.recorded).toEqual(["S-patch"]);
  if (gate === "quality") expect(details.executed).toMatchObject([{ passed: 1, failed: 0 }]);
  const binding = { owner_root: f.owner, source_root: f.source, expected_head: f.head, task_store: join(f.owner, ".swarm", "tasks.db") };
  expect(details.envelope.payload.source_binding).toEqual(binding);
  const row = history(f.owner)[gate];
  expect(row.verdict).toBe("fail");
  const envelope = JSON.parse(row.envelope_json);
  expect(envelope.payload.findings).toContainEqual(finding);
  expect(envelope.payload.source_binding).toEqual(binding);
  expect(envelope.payload.gate_task).toBe(taskId);
  const artifact = join(f.owner, ".swarm", "verdicts", `${taskId}.${gate}.json`);
  expect(JSON.parse(readFileSync(artifact, "utf8")).payload.source_binding).toEqual(binding);
  expect(readFileSync(join(f.source, ".swarm", "tasks.db"), "utf8")).toBe("decoy, not a Task Store");
  expect(existsSync(join(f.source, ".swarm", "verdicts"))).toBe(false);
  // Match the bridge's test-owned signer explicitly; never inherit a host signer/reference here.
  const verified = Bun.spawnSync(["python3", "-c",
    "import json,sys\nfrom pathlib import Path\nfrom swarm.envelope import verify_envelope\n" +
    "assert verify_envelope(json.loads(Path(sys.argv[1]).read_text()))\nassert verify_envelope(json.load(sys.stdin))\n", artifact],
  { cwd: REPO_ROOT,
    env: { PATH: process.env.PATH ?? "/usr/bin:/bin", SWARM_SIGNING_KEY: fixtureSigningKey, SWARM_REQUIRE_KEY: "1", SWARM_PURE_PYTHON: "1" },
    stdin: Buffer.from(row.envelope_json), stdout: "pipe", stderr: "pipe" });
  expect(verified.exitCode, verified.stderr.toString()).toBe(0);
});

test("trusted SWARM_DIR keeps a different repository's canonical store while source remains owner-related", async () => {
  const stateOwner = gitRepo();
  const canonical = join(stateOwner, ".swarm");
  process.env.SWARM_DIR = canonical;
  const f = await fixture();
  await lease(f, "S-rev");
  const reply = await callTool(f.tool("swarm_gate"), { gate: "review", task_id: "S-rev", correlation_id: "source-case",
    source_root: f.source, expected_head: f.head,
    per_target_findings_json: JSON.stringify({ "S-patch": [{ severity: "minor", summary: "retained source-specific note" }] }),
  }, agentCtx(f.owner, "a09-reviewer"));
  expect(reply.details).toHaveProperty("recorded", ["S-patch"]);
  const row = history(f.owner).review;
  const envelope = JSON.parse(row.envelope_json);
  expect(envelope.payload.source_binding).toEqual({
    owner_root: f.owner, source_root: f.source, expected_head: f.head, task_store: join(canonical, "tasks.db"),
  });
  expect(envelope.payload.findings).toContainEqual(expect.objectContaining({ summary: "retained source-specific note" }));
  expect(existsSync(join(canonical, "verdicts", "S-rev.review.json"))).toBe(true);
  expect(existsSync(join(f.owner, ".swarm", "tasks.db"))).toBe(false);
  expect(existsSync(join(f.source, ".swarm", "tasks.db"))).toBe(false);
});

test("ingest JSON text persists nested fields through the real result validator and Task Store", async () => {
  const f = await fixture();
  await lease(f, "S-patch");
  const result = { task_id: "S-patch", state: "IN_REVIEW", correlation_id: "source-case", summary_md: "corrected source",
    metrics: { recovery: { counts: [0, 2], durable: false, absent: null }, labels: ["日本語"] },
    outputs: [{ kind: "code.patch", uri: "file://patch.diff", version: "1", digest: "" }],
    details: { findings: [{ id: "F-1", evidence: { paths: ["src/service.py"], line: 17 } }] } };
  const reply = await callTool(f.tool("swarm_ingest"), { task_id: "S-patch", result_json: JSON.stringify(result) },
    agentCtx(f.owner, "a01-orchestrator"));
  expect(reply.details).toHaveProperty("task.notes_json.result", result);
});

test("registry JSON text reaches nested claim schema validation rather than an empty input", async () => {
  const f = await fixture();
  const input = { schema: [{ path: "spec.replicas", type: "integer", required: true, minimum: 2, maximum: 5 }],
    claim: [{ path: "spec.replicas", type: "integer", value: "3" }] };
  const reply = await callTool(f.tool("swarm_tool_call"), { name: "plat_claim_validate", input_json: JSON.stringify(input) },
    agentCtx(f.owner, "a17-platform-engineer"));
  expect(reply.details).toMatchObject({ state: "SUCCESS", valid: true, checked_count: 1, violation_count: 0 });
});

test("release gate uses the same checked source binding and canonical target rows", async () => {
  const f = await fixture();
  await lease(f, "S-rel");
  const reply = await callTool(f.tool("swarm_gate"), { gate: "release", task_id: "S-rel", correlation_id: "source-case",
    source_root: f.source, expected_head: f.head }, agentCtx(f.owner, "a12-release"));
  expect(reply.details).toHaveProperty("recorded", ["S-patch"]);
  const envelope = JSON.parse(history(f.owner).release.envelope_json);
  expect(envelope.payload.source_binding).toEqual({
    owner_root: f.owner, source_root: f.source, expected_head: f.head, task_store: join(f.owner, ".swarm", "tasks.db"),
  });
  // Missing prerequisite gates must still fail; source binding cannot grant release approval.
  expect(envelope.payload.verdict).toBe("fail");
});

test("native gate routes do not claim the Python-only source binding grammar", () => {
  const checked = Bun.spawnSync(["python3", "-c", [
    "from scripts import qa_gate, rev_gate, sec_gate, rel_plan",
    "for claim in (qa_gate._claims_qa, rev_gate._claims_rev, sec_gate._claims_sec, rel_plan._claims_rel):",
    "    assert claim(['--json'])",
    "    for flag in ('--source-root=/tmp/worktree', '--expected-head=' + 'a' * 40, '--source-root', '--expected-head'):",
    "        assert not claim(['--json', flag])",
    "",
  ].join("\n")], { cwd: REPO_ROOT, stdout: "pipe", stderr: "pipe" });
  expect(checked.exitCode, checked.stderr.toString()).toBe(0);
});

test.each(["stale-head", "dirty", "foreign", "relative", "missing-head", "wrong-correlation", "unleased", "dry-run", "store-override"])(
  "source binding rejects %s without a verdict or source-local Task Store", async (kind) => {
    const f = await fixture();
    if (kind !== "unleased") await lease(f, "S-rev");
    const params: Record<string, unknown> = { gate: "review", task_id: "S-rev", correlation_id: "source-case",
      source_root: f.source, expected_head: f.head };
    if (kind === "stale-head") params.expected_head = git(f.owner, "rev-parse", "HEAD");
    if (kind === "dirty") writeFileSync(join(f.source, "unreviewed.py"), "pass\n");
    if (kind === "foreign") params.source_root = gitRepo();
    if (kind === "relative") params.source_root = "../reviewed";
    if (kind === "missing-head") delete params.expected_head;
    if (kind === "wrong-correlation") params.correlation_id = "unrelated-correlation";
    if (kind === "dry-run") params.dry_run = true;
    if (kind === "store-override") process.env.SWARM_DIR = tmpDir("swarm-foreign-store-");
    await expect(callTool(f.tool("swarm_gate"), params, agentCtx(f.ctx.cwd, "a09-reviewer"))).rejects.toMatchObject({
      code: ["missing-head", "relative", "dry-run"].includes(kind) ? "E-INPUT" :
        ["wrong-correlation", "unleased", "store-override", "foreign"].includes(kind) ? "E-POLICY" : "E-CONTRACT",
    });
    expect(existsSync(join(f.ctx.cwd, ".swarm", "verdicts", "S-rev.review.json"))).toBe(false);
    expect(existsSync(join(f.source, ".swarm"))).toBe(false);
  },
);

test("source override cannot create a missing canonical Task Store", async () => {
  const f = await fixture(undefined, false);
  await expect(callTool(f.tool("swarm_gate"), { gate: "review", task_id: "S-rev", correlation_id: "source-case",
    source_root: f.source, expected_head: f.head }, agentCtx(f.owner, "a09-reviewer"))).rejects.toMatchObject({ code: "E-POLICY" });
  expect(existsSync(join(f.owner, ".swarm", "tasks.db"))).toBe(false);
  expect(existsSync(join(f.source, ".swarm"))).toBe(false);
});

test.each(["dirty", "head"])("source %s changing during a real quality run cannot be signed", async (kind) => {
  const body = kind === "dirty"
    ? "    from pathlib import Path\n    p = Path('test_source.py')\n    p.write_text(p.read_text() + '# changed during gate\\n')\n    assert True\n"
    : "    import subprocess\n    subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'moved during gate'], check=True)\n    assert True\n";
  const f = await fixture(body);
  await lease(f, "S-qa");
  await expect(callTool(f.tool("swarm_gate"), { gate: "quality", task_id: "S-qa", correlation_id: "source-case",
    source_root: f.source, expected_head: f.head }, agentCtx(f.owner, "a08-qa"))).rejects.toMatchObject({ code: "E-CONTRACT" });
  expect(existsSync(join(f.owner, ".swarm", "verdicts", "S-qa.quality.json"))).toBe(false);
  expect(history(f.owner).quality).toBeUndefined();
});
