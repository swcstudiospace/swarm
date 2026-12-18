/**
 * E2 dispatch outcome (P-SPE-20 Phase 5): for every steered prompt the seam records what
 * actually happened — engaged (reconciled against the orchestrator's first swarm_plan),
 * not-engaged (the model never dispatched), or refused (dispatch could not run).
 *
 * The scripted scenarios run the real extension factory end to end: before_agent_start
 * classifies and steers, then the model's behaviour is played as host events/tool calls
 * against a fake bridge, and the `.swarm/events.jsonl` stream is the record under test.
 */
import { describe, expect, test } from "bun:test";
import { appendFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import type { Bridge } from "../src/bridge.ts";
import {
  DispatchOutcomeTracker,
  promptHash,
  readSwarmEvents,
  settleEngagedFromPlan,
  targetsOrchestrator,
} from "../src/dispatch_outcome.ts";
import { engagementRecord } from "../src/hooks.ts";
import { createSwarmExtension } from "../src/index.ts";
import type { ExtensionContext } from "../src/omp-api.ts";
import { callTool, fakeCtx, fakePi, isolateEnv, tmpDir } from "./helpers.ts";

isolateEnv("SWARM_CHILD", "SWARM_AGENT", "SWARM_ROOT", "SWARM_DIR");

const PROMPT = "implement the audit log exporter";
const TASK_INPUT = {
  context: PROMPT,
  tasks: [{ agent: "a01-orchestrator", task: PROMPT, solutionSpace: "an audit log exporter exists" }],
};

interface StreamRecord {
  event?: string;
  decision?: string;
  outcome?: string;
  reason?: string;
  prompt_hash?: string;
  correlation_id?: string;
  match?: string;
  substrate_kind?: string;
  substrate_action?: string;
  schema?: string;
}

function stream(dir: string): StreamRecord[] {
  const path = join(dir, ".swarm", "events.jsonl");
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8")
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as StreamRecord);
}

const outcomes = (dir: string): StreamRecord[] => stream(dir).filter((r) => r.event === "engagement.outcome");
const decisions = (dir: string): StreamRecord[] => stream(dir).filter((r) => r.event === "engagement.decision");

/** A loaded extension whose bridge serves one canned orch_plan result; any other script throws. */
function loaded(workspace: string, activeTools: string[]) {
  const bridge: Bridge = async (req) => {
    if (req.script !== "orch_plan") throw new Error(`unexpected bridge script ${req.script}`);
    return {
      exitCode: 0,
      json: { status: "ok", correlation_id: "corr-e2-test", summary: "planned" },
      swarmDir: join(workspace, ".swarm"),
    };
  };
  const pi = fakePi({ activeTools });
  pi.load(createSwarmExtension({ bridge }));
  return pi;
}

function steered(pi: ReturnType<typeof loaded>, ctx: ExtensionContext): void {
  pi.handler("before_agent_start")({ prompt: PROMPT, systemPrompt: [] }, ctx);
}

describe("scripted dispatch outcomes through the real factory", () => {
  test("non-compliance: a classified prompt whose model never calls task records not-engaged", () => {
    const workspace = tmpDir();
    const ctx = fakeCtx(workspace);
    const pi = loaded(workspace, ["task", "read"]);
    steered(pi, ctx);
    expect(decisions(workspace)).toHaveLength(1);
    expect(decisions(workspace)[0]?.decision).toBe("engage_soft");
    expect(outcomes(workspace)).toHaveLength(0);

    pi.handler("agent_end")({}, ctx);

    const found = outcomes(workspace);
    expect(found).toHaveLength(1);
    expect(found[0]).toMatchObject({
      schema: "swarm.dispatch_outcome.v1",
      event: "engagement.outcome",
      outcome: "not-engaged",
      reason: "no_task_call",
      decision: "engage_soft",
      substrate_kind: "note",
      substrate_action: "engagement.outcome",
    });
    expect(found[0]?.prompt_hash).toBe(decisions(workspace)[0]?.prompt_hash);
    expect(JSON.stringify(found[0])).not.toContain(PROMPT);
  });

  test("compliance: task plus the orchestrator's first swarm_plan records engaged, reconciled by correlation id", async () => {
    const workspace = tmpDir();
    const ctx = fakeCtx(workspace);
    const pi = loaded(workspace, ["task", "read", "swarm_plan"]);
    steered(pi, ctx);

    const guard = pi.handler("tool_call")({ toolName: "task", toolCallId: "task-1", input: TASK_INPUT }, ctx);
    expect(guard).toBeUndefined();
    expect(outcomes(workspace)).toHaveLength(0);

    await callTool(pi.tool("swarm_plan"), { brief: PROMPT, pattern: "feature", risk_class: "medium" }, ctx);

    const found = outcomes(workspace);
    expect(found).toHaveLength(1);
    expect(found[0]).toMatchObject({
      outcome: "engaged",
      reason: "swarm_plan",
      correlation_id: "corr-e2-test",
      match: "prompt_hash",
    });
    expect(found[0]?.prompt_hash).toBe(decisions(workspace)[0]?.prompt_hash);

    // the settled task result and the turn end add no second outcome
    pi.handler("tool_result")({ toolName: "task", toolCallId: "task-1", isError: false }, ctx);
    pi.handler("agent_end")({}, ctx);
    expect(outcomes(workspace)).toHaveLength(1);
  });

  test("refused: no task tool in the session settles refused at steer time (preflight)", () => {
    const workspace = tmpDir();
    const ctx = fakeCtx(workspace);
    const pi = loaded(workspace, ["read"]);
    steered(pi, ctx);
    const found = outcomes(workspace);
    expect(found).toHaveLength(1);
    expect(found[0]).toMatchObject({ outcome: "refused", reason: "no_task_tool" });
    pi.handler("agent_end")({}, ctx);
    expect(outcomes(workspace)).toHaveLength(1);
  });

  test("refused: an orchestrator task call that settles in error records refused", () => {
    const workspace = tmpDir();
    const ctx = fakeCtx(workspace);
    const pi = loaded(workspace, ["task", "read"]);
    steered(pi, ctx);
    pi.handler("tool_call")({ toolName: "task", toolCallId: "task-1", input: TASK_INPUT }, ctx);
    pi.handler("tool_result")({ toolName: "task", toolCallId: "task-1", isError: true }, ctx);
    const found = outcomes(workspace);
    expect(found).toHaveLength(1);
    expect(found[0]).toMatchObject({ outcome: "refused", reason: "task_failed" });
    pi.handler("agent_end")({}, ctx);
    expect(outcomes(workspace)).toHaveLength(1);
  });

  test("not-engaged: a task call that succeeds without any swarm_plan records task_without_plan", () => {
    const workspace = tmpDir();
    const ctx = fakeCtx(workspace);
    const pi = loaded(workspace, ["task", "read"]);
    steered(pi, ctx);
    pi.handler("tool_call")({ toolName: "task", toolCallId: "task-1", input: TASK_INPUT }, ctx);
    pi.handler("tool_result")({ toolName: "task", toolCallId: "task-1", isError: false }, ctx);
    const found = outcomes(workspace);
    expect(found).toHaveLength(1);
    expect(found[0]).toMatchObject({ outcome: "not-engaged", reason: "task_without_plan" });
  });

  test("a pass prompt opens no dispatch and records no outcome", () => {
    const workspace = tmpDir();
    const ctx = fakeCtx(workspace);
    const pi = loaded(workspace, ["task", "read"]);
    pi.handler("before_agent_start")({ prompt: "what is this repo?", systemPrompt: [] }, ctx);
    pi.handler("agent_end")({}, ctx);
    expect(outcomes(workspace)).toHaveLength(0);
  });
});

describe("tracker units", () => {
  const decision = (prompt: string) => engagementRecord({ prompt, systemPrompt: [] }, fakeCtx("/x"), {});

  test("targetsOrchestrator reads the batch shape and the single shape, and nothing else", () => {
    expect(targetsOrchestrator(TASK_INPUT)).toBe(true);
    expect(targetsOrchestrator({ agent: "a01-orchestrator", task: PROMPT })).toBe(true);
    expect(targetsOrchestrator({ tasks: [{ agent: "a05-backend", task: "x" }] })).toBe(false);
    expect(targetsOrchestrator({ context: PROMPT })).toBe(false);
    expect(targetsOrchestrator(undefined)).toBe(false);
    expect(targetsOrchestrator("a01-orchestrator")).toBe(false);
  });

  test("begin opens a pending dispatch only for steered decisions", () => {
    const tracker = new DispatchOutcomeTracker();
    expect(tracker.begin(decision("what is this repo?"))).toBeNull();
    expect(tracker.hasPending).toBe(false);
    expect(tracker.begin(decision(PROMPT))).toBeNull();
    expect(tracker.hasPending).toBe(true);
    expect(tracker.promptHash).toBe(promptHash(PROMPT));
  });

  test("begin with no task tool settles refused immediately for engage decisions but not the gsd handoff", () => {
    const tracker = new DispatchOutcomeTracker();
    const refused = tracker.begin(decision(PROMPT), { hasTask: false });
    expect(refused).toMatchObject({ outcome: "refused", reason: "no_task_tool" });
    expect(tracker.hasPending).toBe(false);
    const gsd = new DispatchOutcomeTracker();
    expect(gsd.begin(decision("/gsd-autonomous build the milestone"), { hasTask: false })).toBeNull();
    expect(gsd.hasPending).toBe(true);
  });

  test("closeRecord distinguishes no task call from a task call without a plan, and honours an existing outcome", () => {
    const noCall = new DispatchOutcomeTracker();
    noCall.begin(decision(PROMPT));
    expect(noCall.closeRecord(undefined)).toMatchObject({ outcome: "not-engaged", reason: "no_task_call" });

    const withCall = new DispatchOutcomeTracker();
    withCall.begin(decision(PROMPT));
    expect(withCall.noteTaskCall(TASK_INPUT)).toBe(true);
    expect(withCall.closeRecord(undefined)).toMatchObject({ outcome: "not-engaged", reason: "task_without_plan" });

    const settled = new DispatchOutcomeTracker();
    settled.begin(decision(PROMPT));
    const existing = settled.settleTaskFailed();
    expect(existing).toMatchObject({ outcome: "refused", reason: "task_failed" });
    const again = new DispatchOutcomeTracker();
    again.begin(decision(PROMPT));
    expect(again.closeRecord(existing ?? undefined)).toBeNull();
    expect(again.hasPending).toBe(false);
  });
});

describe("plan reconciliation against the stream", () => {
  test("settleEngagedFromPlan: exact hash first, envelope fallback second, and only the first plan settles", () => {
    const dir = tmpDir();
    mkdirSync(dir, { recursive: true });
    const decisionRecord = engagementRecord({ prompt: PROMPT, systemPrompt: [] }, fakeCtx("/x"), {});
    appendFileSync(join(dir, "events.jsonl"), `${JSON.stringify(decisionRecord)}\n`, "utf8");

    const engaged = settleEngagedFromPlan(dir, "<signed envelope, not the raw prompt>", "corr-envelope");
    expect(engaged).toMatchObject({ outcome: "engaged", reason: "swarm_plan", correlation_id: "corr-envelope", match: "pending_decision" });
    expect(engaged?.prompt_hash).toBe(decisionRecord.prompt_hash);
    // a second plan call for the same decision records nothing further
    expect(settleEngagedFromPlan(dir, PROMPT, "corr-second")).toBeNull();
    expect(readSwarmEvents(dir).filter((r) => r.event === "engagement.outcome")).toHaveLength(1);
  });

  test("settleEngagedFromPlan with no waiting decision records nothing and creates nothing", () => {
    const dir = tmpDir();
    expect(settleEngagedFromPlan(dir, PROMPT, "corr-none")).toBeNull();
    expect(existsSync(join(dir, "events.jsonl"))).toBe(false);
  });
});
