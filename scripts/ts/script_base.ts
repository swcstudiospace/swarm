#!/usr/bin/env bun
/**
 * Shared CLI for every TypeScript agent script.
 * Mirrors swarm/script_base.py: --task-id --correlation-id --root --json --dry-run
 * Exit 0 ok / 1 finding-fail / 2 taxonomy error.
 */
import { appendFileSync, existsSync, mkdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { swarmDir } from "../../omp/src/paths.ts";
import { walkIndex } from "../../omp/src/continuum.ts";

// Phase 7 D-09: the one TS copy of the path helpers lives in the omp package; re-exported for script consumers.
export { gitToplevel, swarmDir } from "../../omp/src/paths.ts";

export const EXIT = { OK: 0, FAIL: 1, ERROR: 2 } as const;

export type AgentArgs = {
  taskId?: string;
  correlationId?: string;
  json: boolean;
  dryRun: boolean;
  root: string;
  rest: string[];
};

export function parseAgentArgs(argv: string[]): AgentArgs {
  const out: AgentArgs = { json: false, dryRun: false, root: ".", rest: [] };
  walkIndex(0, argv.length, (i) => {
    const tok = argv[i];
    if (tok === "--task-id") out.taskId = argv[i + 1];
    else if (tok === "--correlation-id") out.correlationId = argv[i + 1];
    else if (tok === "--root") out.root = argv[i + 1] ?? ".";
    else {
      if (tok === "--json") out.json = true;
      else if (tok === "--dry-run") out.dryRun = true;
      else out.rest.push(tok);
      return i + 1;
    }
    return i + 2;
  });
  return out;
}

/** Canonical id shape of swarm/script_base.py (TASK_ID_RE and no ".."): the id as the events log may carry it. An absent id stays
 * absent, a safe id stays, and any other value is logged as null so that a credential typed as an id never reaches events.jsonl. */
const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
export function loggedId(value: unknown): unknown {
  if (value === undefined) return undefined;
  return typeof value === "string" && SAFE_ID.test(value) && !value.includes("..") ? value : null;
}

function emitEvent(root: string, payload: Record<string, unknown>): void {
  const dir = swarmDir(root);
  if (!existsSync(dir) && !process.env.SWARM_DIR) return;
  mkdirSync(dir, { recursive: true });
  try {
    writeFileSync(resolve(dir, ".gitignore"), "*", { flag: "wx" }); // D-11: never overwrite
  } catch {}
  const record: Record<string, unknown> = { ...payload };
  ["task_id", "correlation_id"].forEach((key) => {
    if (key in record) record[key] = loggedId(record[key]);
  });
  const line = JSON.stringify({ ts: new Date().toISOString(), ...record }) + "\n";
  appendFileSync(resolve(dir, "events.jsonl"), line);
}

export async function runAgentScript(opts: {
  agentId: string;
  name: string;
  run: (args: AgentArgs) => Promise<Record<string, unknown>> | Record<string, unknown>;
  argv?: string[];
}): Promise<number> {
  const args = parseAgentArgs(opts.argv ?? process.argv.slice(2));
  try {
    const result: Record<string, unknown> = {
      agent: opts.agentId,
      script: opts.name,
      status: "ok",
      ...(await opts.run(args)),
    };
    result.agent ??= opts.agentId;
    result.script ??= opts.name;
    result.status ??= "ok";
    emitEvent(args.root, { type: `script.${opts.name}`, ...result, task_id: args.taskId, correlation_id: args.correlationId });
    if (args.json) {
      console.log(JSON.stringify(result, null, 2));
    } else {
      const status = String(result.status ?? "ok").toUpperCase();
      console.log(`[${opts.agentId}/${opts.name}] ${status}`);
    }
    return result.status === "fail" ? EXIT.FAIL : EXIT.OK;
  } catch (err) {
    const error = {
      agent: opts.agentId,
      script: opts.name,
      status: "error",
      error: { code: "E-DEP", message: err instanceof Error ? err.message : String(err) },
    };
    emitEvent(args.root, { type: `script.${opts.name}.error`, ...error, task_id: args.taskId });
    if (args.json) console.log(JSON.stringify(error, null, 2));
    else console.log(`[${opts.agentId}/${opts.name}] ERROR`);
    return EXIT.ERROR;
  }
}
