/**
 * `/swarm-status <correlation-id>` (14.7 Wave 1, Task 4): a read-only host view of one plan. It makes exactly one
 * bridge call, `orch_status` with `--correlation-id`, and shows its summary. It never falls back to the latest
 * correlation, writes nothing, and starts no model turn (no sendUserMessage, no provider call).
 * /swarm-health (no arguments) and /swarm-results (one correlation id) are the same read-only shape (14.7 AC-02):
 * health reads the latest correlation pointer, results never falls back to it on a parse error.
 */
import type { Bridge, BridgeResult } from "./bridge.ts";
import type { CommandContext, CommandDefinition } from "./omp-api.ts";
import { ID_PATTERN } from "./tools.ts";

export const SWARM_STATUS_USAGE = "usage: /swarm-status \u003ccorrelation-id\u003e";
export const SWARM_HEALTH_USAGE = "usage: /swarm-health";
export const SWARM_RESULTS_USAGE = SWARM_STATUS_USAGE.replace("/swarm-status", "/swarm-results");

/** Exactly one correlation id, surrounding whitespace ignored; anything else is a usage error and never reaches the bridge. */
function parseCorrelationArgs(args: string, usage: string, command: string): { correlationId: string } | { error: string } {
  const correlationId = args.trim();
  if (correlationId === "" || /\s/.test(correlationId)) return { error: usage };
  if (!new RegExp(ID_PATTERN).test(correlationId)) {
    return { error: `${command} refused: invalid correlation id ${JSON.stringify(correlationId)}` };
  }
  return { correlationId };
}

export function parseSwarmStatusArgs(args: string): { correlationId: string } | { error: string } {
  return parseCorrelationArgs(args, SWARM_STATUS_USAGE, "/swarm-status");
}

export function parseSwarmResultsArgs(args: string): { correlationId: string } | { error: string } {
  return parseCorrelationArgs(args, SWARM_RESULTS_USAGE, "/swarm-results");
}

/** No arguments at all: any non-whitespace argument is a usage error and never reaches the bridge. */
export function parseSwarmHealthArgs(args: string): { ok: true } | { error: string } {
  return args.trim() === "" ? { ok: true } : { error: SWARM_HEALTH_USAGE };
}

/**
 * Shows the text to the operator. With a UI it is a notification; without one (`-p`, rpc) it goes to stderr, never
 * stdout, which `--mode json` owns. Unlike /swarm, the info level is shown too, since the result is the whole point.
 */
function show(ctx: CommandContext, text: string, level: "info" | "warning" | "error", command = "/swarm-status"): void {
  if (ctx.hasUI) ctx.ui?.notify(text, level);
  else process.stderr.write(`[${command}] ${text}\n`);
}

/** The backend detail of a failed orch_status answer: its error message, else its summary, else the JSON text. */
function backendDetail(res: BridgeResult): string {
  const err = res.json.error as { message?: unknown } | undefined;
  return typeof err?.message === "string" ? err.message : typeof res.json.summary === "string" ? res.json.summary : JSON.stringify(res.json);
}

export function swarmStatusCommand(bridge: Bridge): CommandDefinition {
  return {
    description: "Show the AgentSwarm Task Store for one correlation id (read-only; no model turn)",
    async handler(args, ctx) {
      const parsed = parseSwarmStatusArgs(args);
      if ("error" in parsed) return show(ctx, parsed.error, "warning");
      let res: BridgeResult;
      try {
        res = await bridge({ script: "orch_status", args: [`--correlation-id=${parsed.correlationId}`], cwd: ctx.cwd });
      } catch (err) {
        return show(ctx, `/swarm-status: ${err instanceof Error ? err.message : String(err)}`, "error");
      }
      if (res.exitCode !== 0) {
        return show(ctx, `/swarm-status: orch_status exit ${res.exitCode}: ${backendDetail(res)}`, "error");
      }
      return show(ctx, typeof res.json.summary === "string" ? res.json.summary : JSON.stringify(res.json), "info");
    },
  };
}

export function swarmHealthCommand(bridge: Bridge): CommandDefinition {
  return {
    description: "Show swarm health from the latest correlation (read-only; no model turn)",
    async handler(args, ctx) {
      const parsed = parseSwarmHealthArgs(args);
      if ("error" in parsed) return show(ctx, parsed.error, "warning", "/swarm-health");
      let res: BridgeResult;
      try {
        res = await bridge({ script: "orch_status", args: [], cwd: ctx.cwd });
      } catch (err) {
        return show(ctx, `/swarm-health: ${err instanceof Error ? err.message : String(err)}`, "error", "/swarm-health");
      }
      if (res.exitCode !== 0) {
        return show(ctx, `/swarm-health: orch_status exit ${res.exitCode}: ${backendDetail(res)}`, "error", "/swarm-health");
      }
      const detail = typeof res.json.summary === "string" ? res.json.summary : JSON.stringify(res.json);
      return show(ctx, `health: ok\n${detail}`, "info", "/swarm-health");
    },
  };
}

/** One task row compactly: its id, state and output count when present; the JSON text otherwise. */
function taskLine(task: unknown): string {
  if (!task || typeof task !== "object" || Array.isArray(task)) return JSON.stringify(task) ?? String(task);
  const row = task as BridgeResult["json"];
  const id = row.task_id ?? row.id ?? row.taskId;
  const parts: string[] = [];
  if (typeof id === "string" || typeof id === "number") parts.push(String(id));
  if (typeof row.state === "string") parts.push(row.state);
  if ("outputs" in row && row.outputs !== undefined) {
    const outputs = row.outputs;
    const shown =
      typeof outputs === "string"
        ? outputs
        : Array.isArray(outputs)
          ? outputs.length
          : outputs && typeof outputs === "object"
            ? Object.keys(outputs).length
            : JSON.stringify(outputs);
    parts.push(`outputs=${shown}`);
  }
  return parts.length ? parts.join(" ") : JSON.stringify(row);
}

/** The tasks array rendered one row per line, or undefined when it carries no rows to prefer over the summary. */
function renderTaskResults(json: BridgeResult["json"]): string | undefined {
  const tasks = json.tasks;
  if (!Array.isArray(tasks) || tasks.length === 0) return undefined;
  return tasks.map(taskLine).join("\n");
}

export function swarmResultsCommand(bridge: Bridge): CommandDefinition {
  return {
    description: "Show task results for one correlation id (read-only; no model turn)",
    async handler(args, ctx) {
      const parsed = parseSwarmResultsArgs(args);
      if ("error" in parsed) return show(ctx, parsed.error, "warning", "/swarm-results");
      let res: BridgeResult;
      try {
        res = await bridge({ script: "orch_status", args: [`--correlation-id=${parsed.correlationId}`], cwd: ctx.cwd });
      } catch (err) {
        return show(ctx, `/swarm-results: ${err instanceof Error ? err.message : String(err)}`, "error", "/swarm-results");
      }
      if (res.exitCode !== 0) {
        return show(ctx, `/swarm-results: orch_status exit ${res.exitCode}: ${backendDetail(res)}`, "error", "/swarm-results");
      }
      const rendered = renderTaskResults(res.json);
      const detail = rendered ?? (typeof res.json.summary === "string" ? res.json.summary : JSON.stringify(res.json));
      return show(ctx, detail, "info", "/swarm-results");
    },
  };
}
