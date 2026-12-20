/** AC-1: typed custom planning and open dictionaries over the real Python bridge. */
import { beforeEach, expect, test } from "bun:test";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { runPy, SwarmToolError } from "../src/bridge.ts";
import { createSwarmExtension } from "../src/index.ts";
import { agentCtx, callTool, ephemeralSigningKey, fakePi, gitRepo, isolateEnv, REPO_ROOT, tmpDir } from "./helpers.ts";

isolateEnv(
  "SWARM_DIR", "SWARM_ROOT", "SWARM_AGENT", "SWARM_AGENT_SESSION", "SWARM_CHILD",
  "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SWARM_AGENTS_FILE", "SWARM_SIGNING_KEY",
  "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE", "SWARM_ALLOW_INSECURE_DEV_KEY",
  "SWARM_REQUIRE_KEY", "HOME", "XDG_CONFIG_HOME", "SUBSTRATE_URL",
);

beforeEach(() => {
  for (const key of ["SWARM_AGENT", "SWARM_AGENT_SESSION", "SWARM_CHILD", "SWARM_TASK_ID",
    "SWARM_CORRELATION_ID", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE",
    "SWARM_ALLOW_INSECURE_DEV_KEY", "SWARM_REQUIRE_KEY", "SUBSTRATE_URL"]) delete process.env[key];
  process.env.SWARM_SIGNING_KEY = ephemeralSigningKey();
  process.env.SWARM_ROOT = REPO_ROOT;
  process.env.HOME = tmpDir("custom-plan-home-");
  process.env.XDG_CONFIG_HOME = tmpDir("custom-plan-config-");
});

type RegistryTool = { name: string; [key: string]: unknown };
type RegistryAgent = { id: string; registered_tools: RegistryTool[] };
type Registry = { agents: RegistryAgent[] };

function registryDocument(): Registry {
  const document = JSON.parse(readFileSync(join(REPO_ROOT, "agents.json"), "utf8")) as Registry;
  const owner = document.agents.find((agent) => agent.id === "A01");
  if (!owner) throw new Error("Registry has no A01 owner");
  const registered = owner.registered_tools.find((tool) => tool.name === "orch_plan_custom");
  // Intake application consumes the fragment. Prefer the installed entry after
  // application; before it, use only the maintained descriptor in a temporary registry.
  const intake = join(REPO_ROOT, "registry", "intake", "A01.controller.tools.json");
  if (!registered || existsSync(intake)) {
    const descriptors = JSON.parse(readFileSync(intake, "utf8")) as RegistryTool[];
    const descriptor = descriptors.find((tool) => tool.name === "orch_plan_custom");
    if (!descriptor) throw new Error("Maintained intake has no custom planner descriptor");
    if (registered) expect(registered).toEqual(descriptor);
    else owner.registered_tools.push(descriptor);
  }
  return document;
}

function setup() {
  const repo = gitRepo();
  const sdir = tmpDir("custom-plan-state-");
  const document = registryDocument();
  const registryPath = join(tmpDir("custom-plan-registry-"), "agents.json");
  writeFileSync(registryPath, JSON.stringify(document));
  process.env.SWARM_AGENTS_FILE = registryPath;
  process.env.SWARM_DIR = sdir;
  const pi = fakePi();
  createSwarmExtension({ bridge: runPy })(pi.api);
  return { repo, sdir, document, registryPath, pi, ctx: agentCtx(repo, "a01-orchestrator", [], false) };
}

function input() {
  return {
    brief: "Read-only maintenance analysis; no host cleanup. Quotes: \" \\ and Unicode: résumé.",
    correlation_id: "custom-omp-test", prefix: "CUSTOM", risk_class: "high", priority: "P1",
    acceptance: ["Do not perform host cleanup.", "Keep nested tasks and dependencies intact."],
    tasks: [
      { id: "rca", agent: "A14", capability: "maint.rca", title: "Read-only analysis", acceptance: ["Analyze only."] },
      { id: "patch", agent: "A05", capability: "code.patch", title: "Authorized patch", depends_on: ["rca"] },
    ],
  };
}

async function rejection(promise: Promise<unknown>): Promise<SwarmToolError> {
  const error: unknown = await promise.then(() => undefined, (value: unknown) => value);
  if (!(error instanceof SwarmToolError)) throw new Error(`Expected SwarmToolError, got ${String(error)}`);
  return error;
}

test("open input dictionary retains nested tasks through real canonical persistence and result serialization", async () => {
  const { pi, ctx, sdir } = setup();
  const offered = input();
  const tool = pi.tool("swarm_tool_call");
  const properties = tool.parameters.properties as Record<string, unknown>;
  expect(properties.input).toMatchObject({ type: "object", additionalProperties: true });
  const result = await callTool(tool, { name: "orch_plan_custom", input: offered }, ctx);
  expect(result.details).toMatchObject({ state: "SUCCESS", status: "ok", pattern: "custom", correlation_id: offered.correlation_id });
  expect(JSON.parse(result.content[0].text!)).toEqual(result.details);
  const snapshot = JSON.parse(readFileSync(join(sdir, "plans", "custom-omp-test.json"), "utf8"));
  expect(snapshot).toMatchObject({ pattern: "custom", brief: offered.brief, risk_class: "high" });
  expect(snapshot.tasks).toHaveLength(2);
  expect(snapshot.tasks).toEqual(expect.arrayContaining([
    expect.objectContaining({
      task_id: "CUSTOM-rca", agent_id: "A14", capability: "maint.rca", title: offered.tasks[0].title,
      state: "PLANNED", acceptance: ["Analyze only."], priority: "P1", dag_depth: 0,
      gates: ["review", "quality", "security", "release"], depends_on: [],
    }),
    expect.objectContaining({
      task_id: "CUSTOM-patch", agent_id: "A05", capability: "code.patch", title: offered.tasks[1].title,
      state: "PLANNED", acceptance: offered.acceptance, priority: "P1", dag_depth: 1,
      gates: ["review", "quality", "security", "release"], depends_on: ["CUSTOM-rca"],
    }),
  ]));
  expect(result.details).toMatchObject({ tasks: snapshot.tasks });
});

test.each(["a05-backend", "a14-maintenance"])("specialist %s cannot spoof registry authority in its payload", async (slug) => {
  const { pi, repo, sdir } = setup();
  const result = await callTool(pi.tool("swarm_tool_call"), {
    name: "orch_plan_custom", input: { ...input(), caller: "A01" },
  }, agentCtx(repo, slug, [], false));
  expect(result.details).toMatchObject({ state: "UNAUTHORIZED", target: "orch_plan_custom" });
  expect(existsSync(join(sdir, "tasks.db"))).toBe(false);
  expect(existsSync(join(sdir, "plans"))).toBe(false);
});

test("open transport still rejects task gate overrides under the strict registry schema", async () => {
  const { pi, ctx, sdir } = setup();
  const offered = input();
  const result = await callTool(pi.tool("swarm_tool_call"), {
    name: "orch_plan_custom", input: { ...offered, tasks: [{ ...offered.tasks[0], gates: [] }] },
  }, ctx);
  expect(result.details).toMatchObject({ state: "INVALID_INPUT", field: "tasks" });
  expect(existsSync(join(sdir, "tasks.db"))).toBe(false);
  expect(existsSync(join(sdir, "plans"))).toBe(false);
});

test("A01 plan mode refuses the WRITE operation without creating a TaskStore", async () => {
  const { pi, repo, sdir } = setup();
  const planned = agentCtx(repo, "a01-orchestrator", [{ type: "mode_change", mode: "plan" }], false);
  const error = await rejection(callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, planned));
  expect(error.code).toBe("E-POLICY");
  expect(existsSync(join(sdir, "tasks.db"))).toBe(false);
  expect(existsSync(join(sdir, "plans"))).toBe(false);
});

test("one loaded extension observes additive registry changes on its next real call", async () => {
  const { pi, ctx, sdir, document, registryPath } = setup();
  const owner = document.agents.find((agent) => agent.id === "A01")!;
  const entry = owner.registered_tools.find((tool) => tool.name === "orch_plan_custom")!;
  owner.registered_tools = owner.registered_tools.filter((tool) => tool.name !== "orch_plan_custom");
  writeFileSync(registryPath, JSON.stringify(document));
  const before = await callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, ctx);
  expect(before.details).toMatchObject({ state: "INVALID_INPUT", field: "name" });
  expect(existsSync(join(sdir, "tasks.db"))).toBe(false);
  owner.registered_tools.push(entry);
  writeFileSync(registryPath, JSON.stringify(document));
  const after = await callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, ctx);
  expect(after.details).toMatchObject({ state: "SUCCESS", pattern: "custom" });
  expect(JSON.parse(readFileSync(join(sdir, "plans", "custom-omp-test.json"), "utf8")).tasks).toHaveLength(2);
});

test("custom planning does not bypass persisted leased signed specialist assignment", async () => {
  const { pi, ctx, sdir } = setup();
  await callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, ctx);
  const offered = { task_id: "CUSTOM-rca", correlation_id: "custom-omp-test" };
  const unleased = await rejection(callTool(pi.tool("swarm_assignment"), offered, ctx));
  expect(unleased.code).toBe("E-POLICY");
  for (const state of ["CLAIMED", "IN_PROGRESS"]) {
    await callTool(pi.tool("swarm_transition"), { task_id: "CUSTOM-rca", state, reason: "test lease" }, ctx);
  }
  const before = readFileSync(join(sdir, "tasks.db"));
  for (const invalid of [{ ...offered, task_id: "missing" }, { ...offered, correlation_id: "wrong-correlation" }]) {
    const denied = await rejection(callTool(pi.tool("swarm_assignment"), invalid, ctx));
    expect(["E-INPUT", "E-CONTRACT"]).toContain(denied.code);
    expect(readFileSync(join(sdir, "tasks.db"))).toEqual(before);
  }
  const assigned = await callTool(pi.tool("swarm_assignment"), offered, ctx);
  expect(assigned.details).toMatchObject({
    status: "ok", assignment_verified: true, agent_slug: "a14-maintenance",
    assignment: { type: "task.assign", target: "A14", payload: { task_id: "CUSTOM-rca", capability: "maint.rca", attempt: 1 } },
  });
  expect(readFileSync(join(sdir, "tasks.db"))).toEqual(before);
  delete process.env.SWARM_SIGNING_KEY;
  const keyless = await rejection(callTool(pi.tool("swarm_assignment"), offered, ctx));
  expect(keyless.code).toBe("E-POLICY");
  expect(readFileSync(join(sdir, "tasks.db"))).toEqual(before);
});

test("keyless custom planning cannot claim a verified execution assignment", async () => {
  const { pi, ctx } = setup();
  delete process.env.SWARM_SIGNING_KEY;
  const result = await callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, ctx);
  expect(result.details).toMatchObject({ state: "SUCCESS", pattern: "custom" });
  expect(result.details).not.toHaveProperty("execution_assignment");
  expect(result.details).not.toHaveProperty("execution_assignment_verified");
});

test("open result dictionary persists nested result values through real ingest while gates remain pending", async () => {
  const { pi, ctx, sdir } = setup();
  await callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, ctx);
  for (const state of ["CLAIMED", "IN_PROGRESS"]) {
    await callTool(pi.tool("swarm_transition"), { task_id: "CUSTOM-rca", state, reason: "test lease" }, ctx);
  }
  const offered = {
    task_id: "CUSTOM-rca", state: "IN_REVIEW", summary_md: 'Analysis only: résumé, "quotes", \\ and\nnewlines.',
    outputs: [{ kind: "impl.notes", uri: "file://analysis.json", version: "1", digest: "" }],
    metrics: { counts: { analyzed: 2, modified: 0 }, samples: [1, false, null, { label: "kept intact" }] },
    needs: { kind: "human_review", items: [{ action: "review analysis", approval: false }] },
  };
  const ingest = pi.tool("swarm_ingest");
  const properties = ingest.parameters.properties as Record<string, unknown>;
  expect(properties.result).toMatchObject({ type: "object", additionalProperties: true });
  const result = await ingest.execute("custom-nested-result", { task_id: "CUSTOM-rca", result: offered }, undefined, undefined, ctx);
  expect(JSON.parse(readFileSync(join(sdir, "results", "ingest-custom-nested-result.json"), "utf8"))).toEqual(offered);
  expect(result.details).toMatchObject({
    status: "ok", task: { task_id: "CUSTOM-rca", state: "IN_REVIEW", notes_json: { result: offered } },
  });
  const status = await callTool(pi.tool("swarm_status"), { correlation_id: "custom-omp-test" }, ctx);
  expect(status.details).toMatchObject({ tasks: expect.arrayContaining([
    expect.objectContaining({ task_id: "CUSTOM-rca", state: "IN_REVIEW", gates_required: ["review", "quality", "security", "release"] }),
  ]) });
});

test("open result transport preserves canonical rejection of invalid task.result states", async () => {
  const { pi, ctx } = setup();
  await callTool(pi.tool("swarm_tool_call"), { name: "orch_plan_custom", input: input() }, ctx);
  for (const state of ["CLAIMED", "IN_PROGRESS"]) {
    await callTool(pi.tool("swarm_transition"), { task_id: "CUSTOM-rca", state, reason: "test lease" }, ctx);
  }
  const error = await rejection(callTool(pi.tool("swarm_ingest"), {
    task_id: "CUSTOM-rca", result: { task_id: "CUSTOM-rca", state: "DONE", metrics: { nested: { retained: true } } },
  }, ctx));
  expect(error.code).toBe("E-CONTRACT");
  const status = await callTool(pi.tool("swarm_status"), { correlation_id: "custom-omp-test" }, ctx);
  expect(status.details).toMatchObject({ tasks: expect.arrayContaining([
    expect.objectContaining({ task_id: "CUSTOM-rca", state: "IN_PROGRESS", attempt: 1 }),
  ]) });
});

