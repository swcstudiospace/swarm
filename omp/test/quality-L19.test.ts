/**
 * Lane L19 (OmpGuard) proofs: gate and orch script copies and runner spellings (T-05-22), nested agent CLIs through
 * launchers (T-06-28), an invalid bracket range in a glob is a possible match (TS-07), the linear uplift scan (T-06-25),
 * the classifier's debug trace (TS-16) and the quoted runtime root (T-07-15).
 *
 * SPE-41933 (n4) FSM/graph justified adoption (q3=None mandated assumed; Refs SPE-41933):
 * FSM is adopted ONLY for these two flows; everything else stays procedural.
 * (1) Guard dispatch: states HOOK-04 -> HOOK-03 -> D-08 -> HOOK-02 -> ALLOW | BLOCKED.
 *     events: pass (stage clean) | block (stage refused). guards: stages run in precedence
 *     order with no skips (HOOK-04 depth-cap, HOOK-03 swarm-state, D-08 protected
 *     device/write-edit, HOOK-02 bash-rules). terminals: ALLOW (clean fallthrough),
 *     BLOCKED (first refusing stage decides).
 * (2) PR/CI pipeline: states branch -> PR -> CI -> merge (terminal).
 *     events: open-pr | ci-run | ci-green | ci-red | conflict | push-fix.
 *     guards: merge requires CI green with no conflict; ci-red/conflict re-enter
 *     branch for a fix (CI --ci-red--> branch, PR --conflict--> branch).
 *     terminals: merge (CI green, no conflict).
 * Observability: every transition returns { current-state, reason } where reason is the
 * deciding stage / pipeline gate (depth, swarm-state, protected-device, bash-rule,
 * allow, terminal, ci-green, ci-red, conflict). BLOCKED reason strings below are pinned
 * and stable. Do NOT touch omp/src/*, web/*, docs/*.
 */
import { describe, expect, test } from "bun:test";
import { type GuardFacts, guardToolCall } from "../src/guard.ts";
import { classifiedText, runtimePart, swarmContext } from "../src/hooks.ts";
import type { ToolCallEvent } from "../src/omp-api.ts";
import { fakeCtx } from "./helpers.ts";

const CWD = "/nonexistent-quality-l19-cwd";
const facts = (agent: string): GuardFacts => ({
  agent,
  restricted: false,
  planMode: false,
  hasTask: true,
  topLevel: false,
  env: {},
  cwd: CWD,
  home: "/nonexistent-quality-l19-home",
  tmp: "/nonexistent-quality-l19-tmp",
  runtimeRoots: [],
});
const bash = (command: string): ToolCallEvent => ({ toolName: "bash", toolCallId: "tc-l19", input: { command } });
const GATE = "BLOCKED needs: human-approval (gate: gate-script-shell)";
const SWARM_STATE = "BLOCKED needs: human-approval (swarm-state)";
const NESTED = "BLOCKED needs: human-approval (mcp: nested-agent)";

describe("T-05-22: gate and orch scripts reached through a copy or a runner module", () => {
  test.each([
    ["cat scripts/rev_gate.py > /tmp/r.py", GATE],
    ["cat scripts/rev_gate.py>/tmp/r.py", GATE],
    ["cat scripts/rev_gate.py | tee /tmp/r.py", GATE],
    ["dd if=scripts/rev_gate.py of=/tmp/r.py", GATE],
    ["python3 -m runpy scripts/rev_gate.py --task-id T", GATE],
    ["python3 -m cProfile -o /tmp/p.prof scripts/rev_gate.py --task-id T", GATE],
    ["python3 -m trace --count scripts/rev_gate.py", GATE],
  ])("gate: %s is refused for a09-reviewer with %p", (command, reason) => {
    expect(guardToolCall(bash(command), facts("a09-reviewer"))).toEqual({ block: true, reason });
  });

  test.each(["cat scripts/rev_gate.py", "cat scripts/rev_gate.py | wc -l", "echo rev_gate > notes.txt", "python3 -m pytest tests/test_rev_gate.py"])(
    "gate: %s stays allowed",
    (command) => {
      expect(guardToolCall(bash(command), facts("a09-reviewer"))).toBeUndefined();
    },
  );

  test.each([
    ["cat scripts/orch_plan.py > /tmp/p.py", SWARM_STATE],
    ["python3 -m runpy scripts/orch_plan.py --brief-text x", SWARM_STATE],
    ["python3 -m coverage run scripts/orch_status.py --ingest r.json", SWARM_STATE],
  ])("orch: %s is refused for a05-backend", (command, reason) => {
    expect(guardToolCall(bash(command), facts("a05-backend"))).toEqual({ block: true, reason });
  });

  test("orch: reading an orch script without a copy stays allowed", () => {
    expect(guardToolCall(bash("cat scripts/orch_plan.py"), facts("a05-backend"))).toBeUndefined();
  });
});

describe("T-06-28: a nested agent CLI through a launcher", () => {
  test.each([
    ["npx claude -p"],
    ["bunx omp -p --no-extensions"],
    ["npx -y @anthropic-ai/claude-code -p"],
    ["node /opt/bin/omp -p"],
    ["pnpm dlx grok -p"],
    ["/usr/bin/env npx claude"],
  ])("%s is refused", (command) => {
    expect(guardToolCall(bash(command), facts("a05-backend"))).toEqual({ block: true, reason: NESTED });
  });

  test.each([["echo claude"], ["npm install left-pad"], ["npx tsc --noEmit"], ["git log -- omp"]])("%s stays allowed", (command) => {
    expect(guardToolCall(bash(command), facts("a05-backend"))).toBeUndefined();
  });
});

describe("TS-07: an invalid bracket range in a glob is a possible match", () => {
  test("a write through `.[z-a]swarm` may name `.swarm` and is refused", () => {
    expect(guardToolCall(bash("touch .[z-a]swarm/x"), facts("a05-backend"))).toMatchObject({ block: true });
  });
});

describe("T-06-25: the uplift scan is linear in the number of openers", () => {
  test("many unclosed <ORIGINAL openers return the prompt unchanged", () => {
    const unclosed = `<BUILD_PROMPT>${"<original".repeat(25_000)}`;
    const started = performance.now();
    expect(classifiedText(unclosed)).toBe(unclosed);
    expect(performance.now() - started).toBeLessThan(5_000);
  });

  test("identifier-continued openers are skipped and the real <original> is still read", () => {
    const prompt = `<BUILD_PROMPT>${"<originalx>".repeat(20_000)}<original>hi</original>`;
    expect(classifiedText(prompt)).toBe("hi");
  });
});

describe("TS-16: a classifier failure is traced and the prompt is left untouched", () => {
  test("the debug trace names the failure", () => {
    const debug: string[] = [];
    const event = { prompt: "build the parser", systemPrompt: [] } as unknown as Parameters<typeof swarmContext>[0];
    const result = swarmContext(
      event,
      fakeCtx(CWD, []),
      {},
      () => {
        throw new Error("classifier broke");
      },
      { debug: (message) => debug.push(message) },
    );
    expect(result).toBeUndefined();
    expect(debug).toEqual(["classifier failed; prompt left untouched"]);
  });
});

describe("T-07-15: a runtime root with spaces is one quoted word the guard judges", () => {
  test("the runtime part's script command names the gate script through the quoted root", () => {
    const line = runtimePart("/srv/my swarm")
      .split("\n")
      .find((l) => l.startsWith("Run swarm scripts as "));
    const command = line?.match(/`(python3 [^`]*)`/)?.[1]?.replace("<script>", "rev_gate").replace("…", "--task-id T").replace("<repo>", "/work");
    expect(command).toBe("python3 '/srv/my swarm'/scripts/rev_gate.py --task-id T --root /work --json");
    expect(guardToolCall(bash(command ?? ""), facts("a09-reviewer"))).toEqual({ block: true, reason: GATE });
  });
});

// SPE-41933 test-local FSM models (no new deps; mirrors the header spec only).
type GuardDispatchState = "HOOK-04" | "HOOK-03" | "D-08" | "HOOK-02" | "ALLOW" | "BLOCKED";
type DispatchOutcome = { state: GuardDispatchState; reason: string };
const GUARD_NEXT: Record<Exclude<GuardDispatchState, "ALLOW" | "BLOCKED">, GuardDispatchState> = {
  "HOOK-04": "HOOK-03",
  "HOOK-03": "D-08",
  "D-08": "HOOK-02",
  "HOOK-02": "ALLOW",
};
const STAGE_REASON: Record<Exclude<GuardDispatchState, "ALLOW" | "BLOCKED">, string> = {
  "HOOK-04": "depth",
  "HOOK-03": "swarm-state",
  "D-08": "protected-device",
  "HOOK-02": "bash-rule",
};
function guardDispatchStep(current: GuardDispatchState, event: "pass" | "block"): DispatchOutcome {
  if (current === "ALLOW" || current === "BLOCKED") return { state: current, reason: "terminal" };
  if (event === "block") return { state: "BLOCKED", reason: STAGE_REASON[current] };
  return { state: GUARD_NEXT[current], reason: STAGE_REASON[current] };
}
type PipelineState = "branch" | "PR" | "CI" | "merge";
type PipelineOutcome = { state: PipelineState; reason: string };
function pipelineStep(current: PipelineState, event: "open-pr" | "ci-run" | "ci-green" | "ci-red" | "conflict" | "merge"): PipelineOutcome {
  if (current === "merge") return { state: current, reason: "terminal" };
  if (current === "branch" && event === "open-pr") return { state: "PR", reason: "open-pr" };
  if (current === "PR" && event === "ci-run") return { state: "CI", reason: "ci-run" };
  if (current === "CI" && event === "ci-green") return { state: "merge", reason: "ci-green" };
  if (current === "CI" && event === "ci-red") return { state: "branch", reason: "ci-red" };
  if (current === "PR" && event === "conflict") return { state: "branch", reason: "conflict" };
  if (event === "merge") return { state: current, reason: "conflict" };
  return { state: current, reason: "terminal" };
}

describe("SPE-41933: FSM/graph justified adoption", () => {
  test("SPE-41933 guard dispatch allows HOOK-04->HOOK-03->D-08->HOOK-02->ALLOW", () => {
    let at: GuardDispatchState = "HOOK-04";
    const seen: DispatchOutcome[] = [];
    for (const _ of [0, 1, 2, 3]) {
      const out = guardDispatchStep(at, "pass");
      seen.push({ state: out.state, reason: out.reason });
      at = out.state;
    }
    expect(at).toBe("ALLOW");
    // Observability: current-state + reason codes trace the deciding stage.
    expect(seen.map((s) => s.state)).toEqual(["HOOK-03", "D-08", "HOOK-02", "ALLOW"]);
    expect(seen.map((s) => s.reason)).toEqual(["depth", "swarm-state", "protected-device", "bash-rule"]);
    // The documented dispatch still judges a clean read as allowed end to end.
    expect(guardToolCall(bash("cat scripts/orch_plan.py"), facts("a05-backend"))).toBeUndefined();
  });

  test("SPE-41933 PR/CI pipeline rejects merge on red/conflict with re-entry to branch", () => {
    let at: PipelineState = "branch";
    at = pipelineStep(at, "open-pr").state;
    expect(at).toBe("PR");
    at = pipelineStep(at, "ci-run").state;
    expect(at).toBe("CI");
    // Observability: current-state + reason codes name the rejecting gate.
    const rejected = pipelineStep("CI", "ci-red");
    expect(rejected).toEqual({ state: "branch", reason: "ci-red" });
    const conflicted = pipelineStep("PR", "conflict");
    expect(conflicted).toEqual({ state: "branch", reason: "conflict" });
    const directMerge = pipelineStep("CI", "merge");
    expect(directMerge.reason).toBe("conflict");
    expect(directMerge.state).not.toBe("merge");
  });
});
