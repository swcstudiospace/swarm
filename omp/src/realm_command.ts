/**
 * `/realm [status|up|down]`: show or change the Realm connection for this session's workspace.
 * Bare `/realm` defaults to `status`. Each subcommand runs the realm CLI once as
 * `realm <subcommand> --workspace <session-cwd>` with a no-shell spawn (the same argv discipline
 * as the bar's `realm status` probe), and shows its output. A refusal (POLICY_DENIED and friends)
 * is shown verbatim: the handler never string-matches daemon output into new meanings.
 */
import { spawn } from "node:child_process";
import type { CommandContext, CommandDefinition } from "./omp-api.ts";

export const REALM_USAGE = "usage: /realm [status|up|down]";

export type RealmSubcommand = "status" | "up" | "down";

/** Bare (or all-whitespace) args default to `status`; anything that is not exactly one subcommand is a usage error. */
export function parseRealmArgs(args: string): { subcommand: RealmSubcommand } | { error: string } {
  const token = args.trim();
  if (token === "") return { subcommand: "status" };
  if (token === "status" || token === "up" || token === "down") return { subcommand: token };
  if (/\s/.test(token)) return { error: REALM_USAGE };
  return { error: `unknown subcommand ${JSON.stringify(token)}\n${REALM_USAGE}` };
}

export interface RealmResult {
  exitCode: number;
  stdout: string;
  stderr: string;
}

/** One realm CLI invocation; argv never carries user text beyond the parsed subcommand, and the spawn never uses a shell. */
export type RealmRunner = (argv: string[], opts: { cwd: string }) => Promise<RealmResult>;

export interface RealmCommandOptions {
  /** Test seam (stubbed spawn); production passes none and runs the real `realm` CLI. */
  run?: RealmRunner;
}

/** The realm CLI against the session workspace: no shell, pipes captured, spawn errors thrown for the handler to show. */
function defaultRealmRun(argv: string[], { cwd }: { cwd: string }): Promise<RealmResult> {
  const { promise, resolve, reject } = Promise.withResolvers<RealmResult>();
  const child = spawn("realm", argv, { cwd, shell: false, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  let stderr = "";
  child.stdout?.setEncoding("utf8").on("data", (chunk: string) => {
    stdout += chunk;
  });
  child.stderr?.setEncoding("utf8").on("data", (chunk: string) => {
    stderr += chunk;
  });
  child.on("error", reject);
  child.on("close", (code) => resolve({ exitCode: code ?? 1, stdout, stderr }));
  return promise;
}

function show(ctx: CommandContext, text: string, level: "info" | "warning" | "error"): void {
  if (ctx.hasUI) ctx.ui?.notify(text, level);
  else process.stderr.write(`[/realm] ${text}\n`);
}

export function realmCommand(opts: RealmCommandOptions = {}): CommandDefinition {
  const run = opts.run ?? defaultRealmRun;
  return {
    description: "Show or change the Realm connection for this session's workspace (bare /realm shows status)",
    async handler(args, ctx) {
      const parsed = parseRealmArgs(args);
      if ("error" in parsed) return show(ctx, parsed.error, "warning");
      const argv = [parsed.subcommand, "--workspace", ctx.cwd];
      let res: RealmResult;
      try {
        res = await run(argv, { cwd: ctx.cwd });
      } catch (err) {
        return show(ctx, `/realm: ${err instanceof Error ? err.message : String(err)}`, "error");
      }
      if (res.exitCode !== 0) {
        const detail = res.stderr.trim() || res.stdout.trim() || `exit ${res.exitCode}`;
        return show(ctx, `/realm ${parsed.subcommand}: realm exit ${res.exitCode}: ${detail}`, "error");
      }
      return show(ctx, res.stdout.trim() || res.stderr.trim() || "(no output)", "info");
    },
  };
}
