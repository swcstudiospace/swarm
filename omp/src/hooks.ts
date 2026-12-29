/**
 * before_agent_start parts.
 * - HOOK-01 context hook (D-09): a pure classifier plus the transform. No bridge, no spawn.
 *   hooks/user_prompt_submit.py mirrors classifyPrompt (D-10); tests/fixtures/classifier_prompts.json pins both.
 * - Engagement record (Phase 1): a deterministic structured decision plus a JSONL append
 *   (node:fs/node:crypto only in engagementRecord/appendEngagement; callers swallow failures).
 * - Dispatch outcome (E2): what actually happened after the decision — engaged / not-engaged /
 *   refused — is recorded by ./dispatch_outcome.ts in the same events.jsonl stream.
 * - Runtime part (Phase 7 OPEN-3 R1): swarm-slug sessions get the absolute runtime root, resolved in the handler
 *   with swarmRoot() (an fs existence check, never a spawn), so specialists find `scripts/` from any workspace.
 */
import { createHash } from "node:crypto";
import { appendFileSync, mkdirSync } from "node:fs";
import { join } from "node:path";
import { swarmRoot } from "./bridge.ts";
import { callingAgent, sessionAgent } from "./context.ts";
import { SWARM_SLUGS } from "./guard.ts";
import { phoenixConfigured, phoenixSessionId, triggerPhoenix } from "./phoenix.ts";
import type { BeforeAgentStartEvent, BeforeAgentStartResult, ExtensionContext } from "./omp-api.ts";
import { unfold, walkIndex } from "./continuum.ts";

/** Prompts containing these (case-insensitive) are owned by other plugins or explicitly opt out. */
export const NEGATIVE = ["/uplift", "/think", "explain only", "/all-in-one:"] as const;

/** Tags the /swarm dispatch prompt so the hook never re-steers the swarm's own dispatch. */
export const DISPATCH_MARKER = "[agent-swarm:dispatch]";

const QUESTION = /^(what|why|how|when|where|who|which|is|are|can|could|does|do|should|explain|describe)\b/i;
const TRIVIAL = /\btypos?\b|^rename\b/i;
const SDLC =
  /\b(build|implement|add|create|fix|refactor|migrate|deploy|release|ship|write tests?|set up|setup|integrate|scaffold|upgrade|orchestrate)\b/i;

export const SWARM_CONTEXT = `## AgentSwarm

This is SDLC work (including requests that say "orchestrate"): route implementation through the AgentSwarm.
Read-only discovery stays in this session. Finish it with read, grep, and glob.
If A01 cannot dispatch, do not mark the whole request blocked and do not mark discovery nodes blocked. Only a specialist spawn waits.
An \`<advisory>\` note of any severity, including a blocker that says to unblock read-only nodes and finish them inline, is the advisor model's balanced-budget review. Keep the advisor. Do that work. The note is not a swarm BLOCKED.
- Call \`task\` exactly once in the batch shape. \`context\` is the request, and it must be a non-empty string. An empty or omitted \`context\` is rejected and A01 never starts.
- \`tasks\` has one item with \`agent: "a01-orchestrator"\`, \`task\` set to that same request, and \`solutionSpace\` set to one sentence naming the goal.
- That task text is a project brief. A01 plans it with \`swarm_plan\` and continues only when the result has \`execution_assignment_verified\` true. The returned \`execution_assignment\` is the signed \`task.assign\`. A prose brief is not itself a signed assignment.
- If \`/swarm\` already returned a signed envelope, pass that envelope unchanged as the task text instead of the raw brief, and still set \`context\` to a non-empty summary of the request.
A01 then dispatches a02–a30 by slug (parallel waves, bounded concurrency).
`;

export const SWARM_CONTEXT_SOFT = `## AgentSwarm

This is SDLC work at or below the deterministic scope threshold: read-only discovery and small work may finish inline in this session.
Read-only discovery stays in this session. Finish it with read, grep, and glob.
Routing through A01 is available when the work grows beyond what finishes inline.
If A01 cannot dispatch, do not mark the whole request blocked and do not mark discovery nodes blocked. Only a specialist spawn waits.
An \`<advisory>\` note of any severity, including a blocker that says to unblock read-only nodes and finish them inline, is the advisor model's balanced-budget review. Keep the advisor. Do that work. The note is not a swarm BLOCKED.
- When routing through A01, call \`task\` exactly once in the batch shape. \`context\` is the request, and it must be a non-empty string. An empty or omitted \`context\` is rejected and A01 never starts.
- \`tasks\` has one item with \`agent: "a01-orchestrator"\`, \`task\` set to that same request, and \`solutionSpace\` set to one sentence naming the goal.
- That task text is a project brief. A01 plans it with \`swarm_plan\` and continues only when the result has \`execution_assignment_verified\` true. The returned \`execution_assignment\` is the signed \`task.assign\`. A prose brief is not itself a signed assignment.
- If \`/swarm\` already returned a signed envelope, pass that envelope unchanged as the task text instead of the raw brief, and still set \`context\` to a non-empty summary of the request.
A01 then dispatches a02–a30 by slug (parallel waves, bounded concurrency).
`;

export const SWARM_CONTEXT_PREFLIGHT = `## AgentSwarm preflight

BLOCKED needs: depth
This session cannot dispatch through A01: no \`task\` tool is available, so no task call may be made.
Do not call \`task\`. Read-only discovery may finish inline in this session with read, grep, and glob.
A01 is available when the work grows and a session with the \`task\` tool routes it in the batch shape.
`;

/** Appended on /gsd-autonomous. Does not refuse the command and does not replace the milestone loop. */
export const GSD_HANDOFF = `## gsd-autonomous

Do not refuse this command.
Run the gsd-autonomous workflow (discuss, plan, execute) for the remaining milestone phases.
Agent Swarm must not block that loop. Read-only discovery stays in this session. If A01 cannot dispatch, finish those nodes with read, grep, and glob. Do not hand off with every node blocked.
When a phase needs implementation, call \`task\` once in the batch shape: \`context\` is the phase brief and must be a non-empty string, and \`tasks\` has one item with \`agent: "a01-orchestrator"\`, that same brief as \`task\`, and a one-sentence \`solutionSpace\`. An empty \`context\` is rejected before A01 starts. A01 plans that brief with \`swarm_plan\`. Do not treat the phase text as an already-signed \`task.assign\`.
An \`<advisory>\` note, including a blocker, is the advisor model's balanced-budget review. Keep the advisor. When it says read-only nodes were wrongly blocked, finish them inline. Do not answer by repeating that the work remains blocked.
GSD owns the milestone. Swarm owns the parallel implementation lanes.
`;

/** True only for SDLC-shaped prompts (D-09). `/gsd-autonomous` is the milestone runner, not a swarm refuse. */
export function classifyPrompt(prompt: string): boolean {
  const t = prompt.trim();
  const low = t.toLowerCase();
  if (!t || t.startsWith("/") || t.startsWith("<system-reminder")) return false;
  if (low.includes(DISPATCH_MARKER) || NEGATIVE.some((n) => low.includes(n))) return false;
  if (t.endsWith("?") || QUESTION.test(t) || TRIVIAL.test(t)) return false;
  return SDLC.test(t);
}

export type EngagementDecision = "engage_hard" | "engage_soft" | "pass" | "gsd_handoff";
export type EngagementReason =
  | "suppressed"
  | "gsd_autonomous"
  | "opt_out_or_dispatch"
  | "question_or_trivial"
  | "sdlc_match"
  | "no_sdlc_match";

export interface EngagementScope {
  files: number;
  lines: number;
}

export interface EngagementClassification {
  decision: EngagementDecision;
  reason: EngagementReason;
  pattern: string;
  scope: EngagementScope;
}

const KNOWN_EXTENSION = /\.(?:ts|tsx|js|jsx|py|rs|md|json|toml|yaml|yml)$/i;
const PATH_WITH_EXTENSION = /[\w.-]+\/[\w./-]*\.\w+/;

/** Deterministic scope estimate (design §6.1, simplified): distinct path-like tokens and the
 * maximum explicit line quantifier. Hard iff files > 3 or lines > 50 (at/below is soft). */
export function estimateScope(text: string): EngagementScope {
  const files = new Set<string>();
  const add = (raw: string, backticked = false): void => {
    const token = raw.trim().replace(/^[`'"(<[{]+/, "").replace(/[`'"\])>,;:.!?]+$/, "");
    if (token && ((backticked && token.includes("/")) || PATH_WITH_EXTENSION.test(token) || KNOWN_EXTENSION.test(token)))
      files.add(token);
  };
  Array.from(text.matchAll(/`([^`]+)`/g), (match) => (match[1] ?? "").trim()).forEach((span) => {
    if (span && !/\s/.test(span) && (span.includes("/") || KNOWN_EXTENSION.test(span))) add(span, true);
  });
  text.replace(/`/g, " ").split(/\s+/).forEach((token) => add(token));
  const lines = Array.from(text.matchAll(/(\d+)\s*(?:lines?|loc)\b/gi), (match) => Number.parseInt(match[1] ?? "0", 10) || 0)
    .reduce((max, count) => Math.max(max, count), 0);
  return { files: files.size, lines };
}

/** Prompt-level structured engagement (design §4-5): classifyPrompt's order, on classifiedText().
 * Session/env/repeat suppression is engagementRecord's layer, not this function's. */
export function classifyEngagement(prompt: string): EngagementClassification {
  let text = prompt;
  try {
    text = classifiedText(prompt);
  } catch {
    text = prompt;
  }
  const scope = estimateScope(text);
  const t = text.trim();
  const low = t.toLowerCase();
  if (/^\s*\/gsd-autonomous(?:\s|$)/i.test(text)) {
    return { decision: "gsd_handoff", reason: "gsd_autonomous", pattern: "GSD_AUTONOMOUS", scope };
  }
  if (!t || t.startsWith("/") || t.startsWith("<system-reminder")) {
    return { decision: "pass", reason: "suppressed", pattern: "NONE", scope };
  }
  if (low.includes(DISPATCH_MARKER)) {
    return { decision: "pass", reason: "opt_out_or_dispatch", pattern: "DISPATCH_MARKER", scope };
  }
  const negative = NEGATIVE.find((n) => low.includes(n));
  if (negative !== undefined) {
    return { decision: "pass", reason: "opt_out_or_dispatch", pattern: `NEGATIVE:${negative}`, scope };
  }
  const question = QUESTION.exec(t);
  if (t.endsWith("?") || question !== null || TRIVIAL.test(t)) {
    const pattern =
      question !== null
        ? `QUESTION:${(question[1] ?? "").toLowerCase()}`
        : /\btypos?\b/i.test(t)
          ? "TRIVIAL:typo"
          : TRIVIAL.test(t)
            ? "TRIVIAL:rename"
            : "QUESTION:?";
    return { decision: "pass", reason: "question_or_trivial", pattern, scope };
  }
  const sdlc = SDLC.exec(t);
  if (sdlc !== null) {
    const hard = scope.files > 3 || scope.lines > 50;
    return {
      decision: hard ? "engage_hard" : "engage_soft",
      reason: "sdlc_match",
      pattern: `SDLC:${sdlc[0].toLowerCase()}`,
      scope,
    };
  }
  return { decision: "pass", reason: "no_sdlc_match", pattern: "NONE", scope };
}

/** Root elements of an Ultrathink/Prompt-Uplift XML; omp replaces the user's prompt with that XML. */
const UPLIFT_ROOT = /^<(BUILD_PROMPT|FIX_PROMPT|RESEARCH_PROMPT|CHANGE_PROMPT|UPLIFTED_PROMPT|uplifted|ultrathink)\b/i;

const ORIGINAL_OPEN = "<original";
const ORIGINAL_CLOSE = "</original>";

/** Index of lowercase ASCII `needle` in `text` at or after `from`, or -1.
 *
 * One forward pass. A character matches only when `ch.toLowerCase()` has length 1 and equals the needle
 * character, so indexes stay on `text`. U+0130 lowercases to two characters; a lowercased copy of the whole
 * prompt would shift the closing tag. */
function indexOfAscii(text: string, needle: string, from: number): number {
  const n = needle.length;
  let matched = 0;
  let found = -1;
  walkIndex(from, text.length, (i) => {
    const low = text.charAt(i).toLowerCase();
    if (low.length === 1 && low === needle.charAt(matched)) {
      matched++;
      if (matched === n) {
        found = i - n + 1;
        return undefined;
      }
    } else matched = low.length === 1 && low === needle.charAt(0) ? 1 : 0;
    return i + 1;
  });
  return found;
}

/** True for one ASCII identifier character (`[a-z0-9_]`). A multi-character lowercase is not a match. */
function isAsciiIdentChar(ch: string): boolean {
  return ch.length === 1 && ((ch >= "a" && ch <= "z") || (ch >= "0" && ch <= "9") || ch === "_");
}

/** The user's own words: the unescaped <ORIGINAL> of an uplift XML, else the prompt unchanged.
 *
 * One forward scan. A regex over every `<ORIGINAL` opener is quadratic: a few hundred kilobytes of unclosed
 * openers used to take seconds (T-06-25). Tags are matched on the original string (see `indexOfAscii`).
 * `&amp;` is decoded last so `&amp;lt;` stays `&lt;`. */
export function classifiedText(prompt: string): string {
  const t = prompt.trim();
  if (!UPLIFT_ROOT.test(t)) return prompt;
  let from = 0;
  // one `<original` per step: a longer tag name (`<originals`) is passed over
  return unfold<string>(() => {
    if (from >= t.length) return prompt;
    const open = indexOfAscii(t, ORIGINAL_OPEN, from);
    if (open < 0) return prompt;
    const boundary = t.charAt(open + ORIGINAL_OPEN.length);
    if (boundary !== "" && isAsciiIdentChar(boundary.toLowerCase())) {
      from = open + ORIGINAL_OPEN.length;
      return;
    }
    const gt = t.indexOf(">", open);
    if (gt < 0) return prompt;
    const close = indexOfAscii(t, ORIGINAL_CLOSE, gt + 1);
    if (close < 0) return prompt;
    return t
      .slice(gt + 1, close)
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .replace(/&quot;/g, '"')
      .replace(/&apos;/g, "'")
      .replace(/&amp;/g, "&");
  });
}

/** A POSIX single-quoted word. A runtime root with spaces or quotes stays one shell word (T-07-15). */
export function shellQuote(text: string): string {
  return `'${text.replace(/'/g, `'"'"'`)}'`;
}

/** Where the fail-open catches in this module report what they swallowed. The default drops it, so production stays silent. */
export interface HookLog {
  debug(message: string, detail?: unknown): void;
}

const NO_LOG: HookLog = { debug: () => {} };

/**
 * The default when the caller passes no logger: the swallowed failure is traced on stderr, never
 * silently dropped. Pass NO_LOG explicitly to opt out. The hook stays fail-open (index.ts HOOK-01
 * wraps the handler in try/catch returning undefined), so a throw here would be swallowed anyway.
 */
const DEFAULT_LOG: HookLog = {
  debug: (message: string, detail?: unknown) => {
    console.debug(`[swarm-hook] ${message}`, detail);
  },
};

/**
 * The systemPrompt with a swarm context appended, or undefined in subagents, swarm children, repeats and non-SDLC prompts.
 * At/below the §6.1 threshold the soft context applies; above it the hard SWARM_CONTEXT; with no `task`
 * tool (opts.hasTask === false) the preflight context applies instead.
 * An uplift XML prompt is classified by its <ORIGINAL>, so HOOK-01 agrees with the headless kickoff (WR-01).
 */
/**
 * Tells the Phoenix control plane that this session was steered; fire-and-forget and fail-open, so it
 * never awaits, throws or changes the hook result. Calls the network only when `SWARM_PHOENIX_URL` is set.
 */
function notifyPhoenix(
  text: string,
  ctx: Pick<ExtensionContext, "sessionManager"> & { cwd?: string },
  env: Record<string, string | undefined>,
): void {
  try {
    if (!phoenixConfigured(env)) return;
    void triggerPhoenix({ task: text, workspace: ctx.cwd, sessionId: phoenixSessionId(ctx.sessionManager) }, env).catch(
      () => {},
    );
  } catch {
    // fail-open: the control-plane trigger never changes the steering decision
  }
}

export function swarmContext(
  event: BeforeAgentStartEvent,
  ctx: Pick<ExtensionContext, "sessionManager"> & { cwd?: string },
  env: Record<string, string | undefined>,
  classify: (prompt: string) => boolean = classifyPrompt,
  log: HookLog = DEFAULT_LOG,
  opts: { hasTask?: boolean } = {},
): BeforeAgentStartResult | undefined {
  const { agent, restricted } = sessionAgent(ctx);
  if (agent !== undefined || restricted) return undefined;
  if (env.SWARM_CHILD === "1" || env.SWARM_AGENT?.trim()) return undefined;
  const prior = event.systemPrompt ?? [];
  let text = event.prompt;
  try {
    text = classifiedText(event.prompt);
  } catch (error) {
    log.debug("classifiedText failed; classifying the raw prompt", error);
    text = event.prompt;
  }
  if (/^\s*\/gsd-autonomous(?:\s|$)/i.test(text)) {
    if (prior.includes(GSD_HANDOFF)) return undefined;
    return { systemPrompt: [...prior, GSD_HANDOFF] };
  }
  if (prior.includes(SWARM_CONTEXT) || prior.includes(SWARM_CONTEXT_SOFT) || prior.includes(SWARM_CONTEXT_PREFLIGHT))
    return undefined;
  try {
    if (!classify(text)) return undefined;
  } catch (error) {
    log.debug("classifier failed; prompt left untouched", error);
    return undefined;
  }
  const steered = (part: string): BeforeAgentStartResult => {
    notifyPhoenix(text, ctx, env);
    return { systemPrompt: [...prior, part] };
  };
  if (opts.hasTask === false) return steered(SWARM_CONTEXT_PREFLIGHT);
  const scope = estimateScope(text);
  return steered(scope.files > 3 || scope.lines > 50 ? SWARM_CONTEXT : SWARM_CONTEXT_SOFT);
}

export interface EngagementRecord {
  schema: "swarm.engagement.v1";
  event: "engagement.decision";
  ts: string;
  decision: EngagementDecision;
  reason: EngagementReason;
  pattern: string;
  prompt_hash: string;
  scope?: EngagementScope;
}

/** One engagement record for a handled prompt, mirroring swarmContext's branches (design §3-4).
 * The hash is over the classified text; the raw prompt never appears in the record. */
export function engagementRecord(
  event: BeforeAgentStartEvent,
  ctx: Pick<ExtensionContext, "sessionManager">,
  env: Record<string, string | undefined>,
): EngagementRecord {
  let text = event.prompt;
  try {
    text = classifiedText(event.prompt);
  } catch {
    text = event.prompt;
  }
  const base = {
    schema: "swarm.engagement.v1" as const,
    event: "engagement.decision" as const,
    ts: new Date().toISOString(),
    prompt_hash: `sha256:${createHash("sha256").update(text, "utf8").digest("hex")}`,
  };
  const { agent, restricted } = sessionAgent(ctx);
  if (agent !== undefined || restricted || env.SWARM_CHILD === "1" || env.SWARM_AGENT?.trim()) {
    return { ...base, decision: "pass", reason: "suppressed", pattern: "SESSION_SUPPRESSED" };
  }
  const prior = event.systemPrompt ?? [];
  if (/^\s*\/gsd-autonomous(?:\s|$)/i.test(text)) {
    if (prior.includes(GSD_HANDOFF)) return { ...base, decision: "pass", reason: "suppressed", pattern: "SESSION_SUPPRESSED" };
    return { ...base, decision: "gsd_handoff", reason: "gsd_autonomous", pattern: "GSD_AUTONOMOUS" };
  }
  if (prior.includes(SWARM_CONTEXT) || prior.includes(SWARM_CONTEXT_SOFT) || prior.includes(SWARM_CONTEXT_PREFLIGHT)) {
    return { ...base, decision: "pass", reason: "suppressed", pattern: "SESSION_SUPPRESSED" };
  }
  const classified = classifyEngagement(text);
  return {
    ...base,
    decision: classified.decision,
    reason: classified.reason,
    pattern: classified.pattern,
    ...(classified.reason === "sdlc_match" ? { scope: classified.scope } : {}),
  };
}

/** Append one engagement record as one JSONL line under `dir` (one attempt; the caller swallows throws). */
export function appendEngagement(record: EngagementRecord, dir: string): void {
  mkdirSync(dir, { recursive: true });
  appendFileSync(join(dir, "events.jsonl"), `${JSON.stringify(record)}\n`, "utf8");
}

export const RUNTIME_HEADING = "## AgentSwarm runtime";

/** The label of the runtime part's root line; the omp preamble tells specialists to read that line. */
export const RUNTIME_ROOT_LABEL = "Runtime root:";

/** The runtime part for an absolute runtime root; the omp preamble reads its RUNTIME_ROOT_LABEL line.
 * The command quotes the root, so a path containing spaces is one shell word and the guard can see the script. */
export function runtimePart(root: string): string {
  const scripts = `${shellQuote(root)}/scripts/<script>.py`;
  return `${RUNTIME_HEADING}

${RUNTIME_ROOT_LABEL} ${root}
Run swarm scripts as \`python3 ${scripts} … --root <repo> --json\`, where \`<repo>\` is the git toplevel of your working directory.
`;
}

/**
 * The systemPrompt with the runtime part appended, for sessions whose calling agent is a swarm slug (session_init
 * agent, else SWARM_AGENT in a headless `-p` session, SWARM_CHILD included). Undefined for every other session,
 * when a runtime part is already present, and on any error (fail-open: the prompt stays untouched).
 */
export function runtimeContext(
  event: BeforeAgentStartEvent,
  ctx: Pick<ExtensionContext, "sessionManager">,
  root: () => string = swarmRoot,
  log: HookLog = NO_LOG,
): BeforeAgentStartResult | undefined {
  try {
    const agent = callingAgent(ctx);
    if (agent === undefined || !SWARM_SLUGS.includes(agent)) return undefined;
    const prior = event.systemPrompt ?? [];
    if (prior.some((p) => p.startsWith(`${RUNTIME_HEADING}\n`))) return undefined;
    return { systemPrompt: [...prior, runtimePart(root())] };
  } catch (error) {
    log.debug("runtime part failed; prompt left untouched", error);
    return undefined;
  }
}
