/**
 * agent-swarm omp extension entry (omp/package.json `omp.extensions`).
 * omp calls the factory once per session (subagents included), so it only registers:
 * no fs calls, no spawns, no `pi` action calls, no module-scope state (TOOL-01). Runtime actions such as
 * getActiveTools run only inside handlers.
 */
import { existsSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { type Bridge, type Inflight, killInflight, runPy } from "./bridge.ts";
import { verifyCapabilityManifestAtStartup } from "./capabilities.ts";
import { swarmCommand } from "./commands.ts";
import { callingAgent, inPlanMode, sessionAgent } from "./context.ts";
import { GUARD_ERROR_PREFIX, type GuardFacts, guardToolCall, inSwarm, ORCHESTRATOR, parseSignerDenyPaths } from "./guard.ts";
import { appendDispatchOutcome, DispatchOutcomeTracker, settleDispatchClose, targetsOrchestrator } from "./dispatch_outcome.ts";
import { appendEngagement, engagementRecord, runtimeContext, swarmContext } from "./hooks.ts";
import { realmCommand } from "./realm_command.ts";
import { type BarEvent, createSwarmBar, type SwarmBarOptions } from "./swarm_bar.ts";
import { swarmHealthCommand, swarmResultsCommand, swarmStatusCommand } from "./swarm_status.ts";
import { buildTools } from "./tools.ts";

function taskResult(event: unknown): { toolCallId: string | undefined; isError: boolean } | undefined {
  if (!event || typeof event !== "object" || !("toolName" in event) || event.toolName !== "task") return undefined;
  const toolCallId = "toolCallId" in event && typeof event.toolCallId === "string" ? event.toolCallId : undefined;
  return { toolCallId, isError: "isError" in event && event.isError === true };
}

export interface SwarmExtensionOptions {
  bridge: Bridge;
  /** Test seams of the third bar (clocks, timers, env, stderr); production passes none. */
  bar?: SwarmBarOptions;
}

export function createSwarmExtension({ bridge, bar: barOptions }: SwarmExtensionOptions): ExtensionFactory {
  return (pi) => {
    // Kill switch: SWARM_DISABLED=1 registers nothing (no tools, /swarm, hooks, guard or bar), so a stuck or
    // misconfigured swarm can never block the operator's own session. Read per call, so `SWARM_DISABLED=1 omp` works.
    if (process.env.SWARM_DISABLED === "1") return;
    // WR-01: this session's children only — a sibling session's shutdown never reaches them
    const inflight: Inflight = new Set();
    // the third bar is per session, like inflight: a sibling session never paints this session's rows
    const bar = createSwarmBar(pi, barOptions);
    const scoped: Bridge = (req) => bridge({ ...req, inflight });
    // E2 dispatch outcome: this session's pending steered dispatch, settled by the handlers below
    const dispatch = new DispatchOutcomeTracker();
    // The .swarm dir holding this session's events.jsonl, or undefined when the cwd does not exist
    // (a nonexistent cwd has no swarm dir: skip the event rather than create one; never spawn to resolve it)
    const outcomeDir = (ctx: ExtensionContext): string | undefined =>
      existsSync(ctx.cwd) ? (process.env.SWARM_DIR ? resolve(process.env.SWARM_DIR) : join(ctx.cwd, ".swarm")) : undefined;
    // Close the pending dispatch against the stream (an engaged record may already be there); fail-open.
    const closeDispatch = (ctx: ExtensionContext): void => {
      try {
        const dir = outcomeDir(ctx);
        if (dir !== undefined && dispatch.hasPending) settleDispatchClose(dispatch, dir);
      } catch {
        // fail-open: outcome eventing never blocks the session
      }
    };
    buildTools(scoped).forEach((tool) => pi.registerTool(tool));
    // ORCH-03 (D-11): the same scoped bridge, so session_shutdown also sweeps the command's python child
    pi.registerCommand("swarm", swarmCommand(pi, scoped, {}));
    // swarm-status, swarm-health and swarm-results: read-only orch_status views (no writes, no model turn)
    pi.registerCommand("swarm-status", swarmStatusCommand(scoped));
    pi.registerCommand("swarm-health", swarmHealthCommand(scoped));
    pi.registerCommand("swarm-results", swarmResultsCommand(scoped));
    // /realm: the session workspace's Realm connection (status by default); the CLI runs inside the handler only
    pi.registerCommand("realm", realmCommand());
    // The bar is display-only: nothing it does may change a decision or throw into the host.
    const display = (fn: () => void): void => {
      try {
        fn();
      } catch {
        // display only
      }
    };
    const barEvent = (ctx: ExtensionContext, name: BarEvent): void => display(() => bar.event(ctx, name));
    // D-07: group-kill this session's in-flight python children when it ends (registration only, no I/O)
    pi.on("session_shutdown", (_event, ctx) => {
      closeDispatch(ctx);
      killInflight(inflight);
      display(() => bar.stop());
    });
    // DESIGN 6: mount at the first eligible event and keep the bar for the session; re-mount one deferral after the events that
    // move the other bars (the restack protocol keeps the order: swarm above Ultrathink)
    (["session_start", "session_switch", "agent_start", "turn_start", "turn_end", "tool_execution_start", "tool_execution_end", "agent_end"] as const).forEach((name) => {
      pi.on(name, (event, ctx) => {
        // Startup drift check (TOOL-01: the factory stays I/O-free): on session_start the published
        // omp/capability-manifest.json must be byte-identical to docs/capability-manifest.json;
        // drift throws and fails startup.
        if (name === "session_start") verifyCapabilityManifestAtStartup();
        // omp emits tool_execution_end for every outcome, including a call another extension blocked or an abort: unlike
        // tool_result it always arrives, so it is what settles a `task` row whose call never ran
        if (name === "agent_end") closeDispatch(ctx);
        if (name === "tool_execution_end") {
          display(() => {
            const result = taskResult(event);
            if (result) bar.taskResult(ctx, result.toolCallId, result.isError);
          });
        }
        barEvent(ctx, name);
      });
    });
    // HOOK-01 (D-09): SDLC prompts in a top-level session get the AgentSwarm context; fail-open on any error.
    // OPEN-3 R1: swarm-slug sessions get the runtime part instead (the two never apply to the same session).
    pi.on("before_agent_start", (event, ctx) => {
      barEvent(ctx, "before_agent_start");
      let result: BeforeAgentStartResult | undefined;
      let hasTask: boolean | undefined;
      try {
        try {
          hasTask = pi.getActiveTools().includes("task");
        } catch {
          hasTask = undefined;
        }
        result = swarmContext(event, ctx, process.env, undefined, undefined, { hasTask }) ?? runtimeContext(event, ctx);
      } catch {
        return undefined;
      }
      try {
        const dir = outcomeDir(ctx);
        if (dir !== undefined) {
          const record = engagementRecord(event, ctx, process.env);
          appendEngagement(record, dir);
          // E2: a steered decision opens a pending dispatch; the preflight steer settles refused at once
          const immediate = dispatch.begin(record, { hasTask });
          if (immediate !== null) appendDispatchOutcome(immediate, dir);
        }
      } catch {
        // fail-open: engagement eventing never blocks or rewrites the prompt
      }
      return result;
    });
    // HOOK-03/04 guard. omp turns a throwing handler into a block (D-02): an error blocks inside a swarm
    // session and returns undefined outside one, so the operator's own tools never break.
    pi.on("tool_call", (event, ctx) => {
      const env = process.env;
      let known: Pick<GuardFacts, "agent" | "topLevel"> = { agent: undefined, topLevel: false };
      // TS-01: until the session log is read the caller is unknown; an unreadable log then falls back to the swarm env marker
      let unreadable = true;
      try {
        const { restricted, topLevel } = sessionAgent(ctx);
        known = { agent: callingAgent(ctx), topLevel };
        unreadable = false;
        // getActiveTools only for A01: the depth-cap check is the only reader (D-06).
        // The same list distinguishes a real cap from the advisor review surface.
        const activeTools = known.agent === ORCHESTRATOR ? pi.getActiveTools() : undefined;
        const hasTask = activeTools !== undefined ? activeTools.includes("task") : true;
        // D-08: the runtime roots bridge.swarmRoot() picks from (env SWARM_ROOT, the package's repo), spelled without fs
        const root = env.SWARM_ROOT?.trim();
        const runtimeRoots = [...(root ? [resolve(root)] : []), resolve(import.meta.dir, "..", "..")];
        const signerReadPaths = parseSignerDenyPaths(env.SWARM_SIGNER_DENY_PATHS);
        const facts = { ...known, restricted, planMode: inPlanMode(ctx), hasTask, activeTools, env, cwd: ctx.cwd, home: homedir(), tmp: tmpdir(), runtimeRoots, signerReadPaths };
        const decision = guardToolCall(event, facts);
        // E2: an orchestrator `task` call the guard blocks settles the pending dispatch refused; an accepted one is noted
        if (event.toolName === "task" && dispatch.hasPending && targetsOrchestrator(event.input)) {
          if (decision?.block) {
            try {
              const dir = outcomeDir(ctx);
              const refused = dispatch.settleBlocked();
              if (dir !== undefined && refused !== null) appendDispatchOutcome(refused, dir);
            } catch {
              // fail-open: outcome eventing never changes the guard decision
            }
          } else {
            dispatch.noteTaskCall(event.input);
          }
        }
        // an accepted `task` call is the bar's last-resort row source (the bus and live.json are richer when present)
        if (!decision?.block && event.toolName === "task") display(() => bar.taskSpawn(ctx, event.input, event.toolCallId));
        return decision;
      } catch (err) {
        if (!inSwarm({ agent: known.agent, topLevel: known.topLevel || unreadable, env })) return undefined;
        return { block: true, reason: `${GUARD_ERROR_PREFIX}${err instanceof Error ? err.message : String(err)})` };
      }
    });
    // tool_result is the parent-side signal that the `task` call finished: it settles the rows the bus does not own.
    pi.on("tool_result", (event, ctx) => {
      display(() => {
        const result = taskResult(event);
        if (result) bar.taskResult(ctx, result.toolCallId, result.isError);
      });
      // E2: a settled orchestrator `task` call decides the pending dispatch — an error is a refusal;
      // a success is engaged only when the plan tool already reconciled it in the stream, else not-engaged
      try {
        const result = taskResult(event);
        if (result && dispatch.hasPending && dispatch.taskSeen) {
          const dir = outcomeDir(ctx);
          if (dir !== undefined) {
            if (result.isError) {
              const refused = dispatch.settleTaskFailed();
              if (refused !== null) appendDispatchOutcome(refused, dir);
            } else {
              settleDispatchClose(dispatch, dir);
            }
          }
        }
      } catch {
        // fail-open: outcome eventing never changes a tool result
      }
    });
  };
}

export default createSwarmExtension({ bridge: runPy });
