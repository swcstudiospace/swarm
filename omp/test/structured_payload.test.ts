/** Lossless JSON transport through the published tool schemas, including schema-projecting hosts. */
import { expect, test } from "bun:test";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import type { Bridge, BridgeRequest } from "../src/bridge.ts";
import { buildTools } from "../src/tools.ts";
import { agentCtx, callTool, gitRepo, isolateEnv, tmpDir } from "./helpers.ts";

isolateEnv("SWARM_DIR", "SWARM_AGENT");

type Schema = { type?: string; properties?: Record<string, Schema>; items?: Schema };

/** The affected host surface projects object keys to declared properties, ignoring dynamic-map schemas. */
function project(value: unknown, schema: Schema): unknown {
  if (schema.type === "object" && value !== null && typeof value === "object" && !Array.isArray(value)) {
    return Object.fromEntries(Object.entries(value).filter(([key]) => schema.properties?.[key] !== undefined)
      .map(([key, item]) => [key, project(item, schema.properties![key])]));
  }
  if (schema.type === "array" && Array.isArray(value)) return value.map((item) => project(item, schema.items ?? {}));
  return value;
}

function setup() {
  const sdir = tmpDir("swarm-payload-dir-");
  process.env.SWARM_DIR = sdir;
  const repo = gitRepo();
  const calls: BridgeRequest[] = [];
  const bridge: Bridge = async (req) => {
    calls.push(req);
    return { exitCode: 0, swarmDir: sdir, json: { status: "ok", result: { state: "SUCCESS", nested: { retained: [false, 0, null] } } } };
  };
  const tools = buildTools(bridge);
  const tool = (name: string) => tools.find((entry) => entry.name === name)!;
  return { sdir, repo, calls, tool };
}

test("schema-projecting host retains the full nested ingest result using result_json", async () => {
  const { sdir, repo, calls, tool } = setup();
  const ingest = tool("swarm_ingest");
  const result = {
    task_id: "P-work", state: "IN_REVIEW", correlation_id: "payload-case",
    outputs: [{ kind: "code.patch", uri: "file://patch.diff", digest: "sha256:example" }],
    metrics: { measurements: [{ count: 0, observed: true, optional: null }], labels: { unicode: "日本語" } },
    verdicts: { review: { verdict: "fail", findings: [{ id: "F-1", severity: "major", evidence: { lines: [3, 4] } }] } },
  };
  const schema = ingest.parameters as Schema;
  expect(project({ task_id: result.task_id, result }, schema)).toEqual({ task_id: result.task_id, result: {} });
  const params = project({ task_id: result.task_id, result_json: JSON.stringify(result) }, schema) as Record<string, unknown>;
  await ingest.execute("payload-ingest", params, undefined, undefined, agentCtx(repo, "a01-orchestrator"));
  expect(JSON.parse(readFileSync(join(sdir, "results", "ingest-payload-ingest.json"), "utf8"))).toEqual(result);
  expect(calls[0].args).toContain(`--root=${repo}`);
});

test("schema-projecting host retains dynamic target keys and every finding field", async () => {
  const { sdir, repo, calls, tool } = setup();
  const gate = tool("swarm_gate");
  const findings = { "P-work": [{ id: "F-1", severity: "major", kind: "semantic", summary: "durable recovery failed",
    evidence: "line 17\nvalue must remain", location: "src/service.py:17", ac_ref: "AC-2", owner_suggestion: "A05" }], "P-other": [] };
  const params = project({ gate: "review", task_id: "P-review", correlation_id: "payload-case",
    per_target_findings_json: JSON.stringify(findings) }, gate.parameters as Schema) as Record<string, unknown>;
  await gate.execute("payload-findings", params, undefined, undefined, agentCtx(repo, "a09-reviewer"));
  expect(JSON.parse(readFileSync(join(sdir, "results", "findings-payload-findings.json"), "utf8"))).toEqual(findings);
  expect(calls[0].script).toBe("rev_gate");
});

test("schema-projecting host retains arbitrary nested registry input and returns structured result", async () => {
  const { repo, calls, tool } = setup();
  const registry = tool("swarm_tool_call");
  const input = { risk: "high", nested: { counts: [0, 2], enabled: false, absent: null }, text: "x\n日本語" };
  const params = project({ name: "orch_budget_class", input_json: JSON.stringify(input) }, registry.parameters as Schema) as Record<string, unknown>;
  const result = await callTool(registry, params, agentCtx(repo, "a01-orchestrator"));
  expect(JSON.parse(calls[0].args.find((arg) => arg.startsWith("--input="))!.slice("--input=".length))).toEqual(input);
  expect(result.details).toEqual({ state: "SUCCESS", nested: { retained: [false, 0, null] } });
});

test("ambiguous, malformed and non-object payloads fail before bridge/input-file writes", async () => {
  const { repo, sdir, calls, tool } = setup();
  for (const [name, field, base, agent] of [
    ["swarm_ingest", "result", { task_id: "P-work" }, "a01-orchestrator"],
    ["swarm_gate", "per_target_findings", { gate: "review", task_id: "P-review", correlation_id: "payload-case" }, "a09-reviewer"],
    ["swarm_tool_call", "input", { name: "orch_budget_class" }, "a01-orchestrator"],
  ] as const) {
    for (const payload of [
      { [field]: {}, [`${field}_json`]: "{}" },
      { [`${field}_json`]: "{" }, { [`${field}_json`]: "[]" },
      { [`${field}_json`]: "null" }, { [`${field}_json`]: "42" }, { [`${field}_json`]: 42 },
    ]) {
      await expect(callTool(tool(name), { ...base, ...payload }, agentCtx(repo, agent))).rejects.toMatchObject({ code: "E-INPUT" });
    }
  }
  expect(calls).toHaveLength(0);
  expect(existsSync(join(sdir, "results"))).toBe(false);
});

test("source flags remain owner-rooted and cannot replace Task Store or signer arguments", async () => {
  const { repo, calls, tool } = setup();
  await callTool(tool("swarm_gate"), { gate: "review", task_id: "P-review", correlation_id: "payload-case",
    source_root: "/absolute/reviewed/worktree", expected_head: "a".repeat(40), root: "/forged", swarm_dir: "/forged",
  }, agentCtx(repo, "a09-reviewer"));
  expect(calls[0].args).toEqual([`--root=${repo}`, "--task-id=P-review", "--correlation-id=payload-case",
    "--source-root=/absolute/reviewed/worktree", `--expected-head=${"a".repeat(40)}`]);
  expect(calls[0].cwd).toBe(repo);
  for (const fields of [{ source_root: "/absolute/worktree" }, { expected_head: "a".repeat(40) },
    { source_root: "/absolute/worktree", expected_head: "HEAD" }]) {
    await expect(callTool(tool("swarm_gate"), { gate: "review", task_id: "P-review", correlation_id: "payload-case", ...fields },
      agentCtx(repo, "a09-reviewer"))).rejects.toMatchObject({ code: "E-INPUT" });
  }
  expect(calls).toHaveLength(1);
});
