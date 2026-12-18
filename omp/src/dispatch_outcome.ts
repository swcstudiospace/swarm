/**
 * Dispatch outcome record (P-SPE-20 Phase 5, E2): closes the advisory seam named in forensic D-1.
 *
 * HOOK-01 is a pure classifier plus a transform: it appends steering text and logs an engagement
 * *decision* (`engagement.decision`, hooks.ts), but nothing recorded what actually happened next —
 * a model that ignored the steering was indistinguishable from one that dispatched. This module
 * records the outcome for every steered prompt, in the same `.swarm/events.jsonl` stream as the
 * decision it settles, keyed by the decision's `prompt_hash`:
 *
 * - `engaged` — reconciled against the orchestrator's first `swarm_plan` call: the plan tool
 *   settles the oldest unsettled decision in the stream, preferring an exact prompt-hash match
 *   with the plan brief, and the outcome carries that plan's correlation id.
 * - `not-engaged` — the turn/session closed with no reconciled `swarm_plan`: the model never
 *   called `task` (`no_task_call`), or A01 was spawned but never planned (`task_without_plan`).
 * - `refused` — dispatch was attempted or offered but could not run: no `task` tool in the
 *   session (`no_task_tool`, the preflight steer), the guard blocked the A01 `task` call
 *   (`task_blocked`), or that call settled in error before any plan (`task_failed`).
 *
 * The record is a prepared Substrate event record: `substrate_kind` is the closed EVENT_KINDS
 * kind it tees as (`note` — no new kind is introduced) and the outcome rides as the payload
 * action `engagement.outcome`. The raw prompt never appears in the record; identity is the
 * decision's sha256 prompt hash.
 *
 * Everything here is fail-open by contract of its callers: recording an outcome never blocks,
 * rewrites or throws into a prompt, a tool call or a plan.
 */
import { createHash } from "node:crypto";
import { appendFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { classifiedText, type EngagementDecision, type EngagementRecord } from "./hooks.ts";
import { ORCHESTRATOR } from "./guard.ts";

export type DispatchOutcome = "engaged" | "not-engaged" | "refused";

export type DispatchOutcomeReason =
  | "swarm_plan"
  | "no_task_call"
  | "task_without_plan"
  | "no_task_tool"
  | "task_blocked"
  | "task_failed";

/** How an engaged outcome was reconciled against a swarm_plan call. */
export type DispatchMatch = "prompt_hash" | "pending_decision";

export interface DispatchOutcomeRecord {
  schema: "swarm.dispatch_outcome.v1";
  event: "engagement.outcome";
  ts: string;
  prompt_hash: string;
  decision: EngagementDecision;
  outcome: DispatchOutcome;
  reason: DispatchOutcomeReason;
  /** Closed EVENT_KINDS kind this record is prepared for (Substrate /events, via the tee). */
  substrate_kind: "note";
  /** Payload action on that kind; the swarm event type the tee maps from. */
  substrate_action: "engagement.outcome";
  correlation_id?: string;
  match?: DispatchMatch;
}

/** The steered decisions that create a dispatch expectation; `pass` decisions expect nothing. */
const STEERED: ReadonlySet<EngagementDecision> = new Set(["engage_hard", "engage_soft", "gsd_handoff"]);

/** sha256 over the classified text, in the engagement record's format (`sha256:<hex>`). */
export function promptHash(text: string): string {
  let classified = text;
  try {
    classified = classifiedText(text);
  } catch {
    classified = text;
  }
  return `sha256:${createHash("sha256").update(classified, "utf8").digest("hex")}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * True when a host `task` call input targets the orchestrator: the batch shape
 * (`tasks: [{agent: "a01-orchestrator", ...}]`) the steering asks for, or a single-task
 * shape carrying `agent` at the top level.
 */
export function targetsOrchestrator(input: unknown): boolean {
  if (!isRecord(input)) return false;
  if (input.agent === ORCHESTRATOR) return true;
  const tasks = input.tasks;
  return Array.isArray(tasks) && tasks.some((t) => isRecord(t) && t.agent === ORCHESTRATOR);
}

export interface PendingDispatch {
  prompt_hash: string;
  decision: EngagementDecision;
  taskSeen: boolean;
}

function buildRecord(
  pending: PendingDispatch,
  outcome: DispatchOutcome,
  reason: DispatchOutcomeReason,
  extra: { correlation_id?: string; match?: DispatchMatch } = {},
): DispatchOutcomeRecord {
  return {
    schema: "swarm.dispatch_outcome.v1",
    event: "engagement.outcome",
    ts: new Date().toISOString(),
    prompt_hash: pending.prompt_hash,
    decision: pending.decision,
    outcome,
    reason,
    substrate_kind: "note",
    substrate_action: "engagement.outcome",
    ...(extra.correlation_id !== undefined ? { correlation_id: extra.correlation_id } : {}),
    ...(extra.match !== undefined ? { match: extra.match } : {}),
  };
}

/**
 * One session's pending dispatch expectation. Pure state, no I/O: the extension wiring
 * appends the records this tracker returns (mirroring how hooks.ts splits engagementRecord
 * from appendEngagement), so a settle decision is testable without a filesystem.
 */
export class DispatchOutcomeTracker {
  private pending: PendingDispatch | undefined;

  get hasPending(): boolean {
    return this.pending !== undefined;
  }

  get taskSeen(): boolean {
    return this.pending?.taskSeen === true;
  }

  get promptHash(): string | undefined {
    return this.pending?.prompt_hash;
  }

  /**
   * Open a pending dispatch for a steered engagement decision. Returns the immediate
   * `refused / no_task_tool` record when the session has no `task` tool (the preflight
   * steer), otherwise null. A `pass` decision opens nothing and returns null.
   */
  begin(record: EngagementRecord, opts: { hasTask?: boolean } = {}): DispatchOutcomeRecord | null {
    if (!STEERED.has(record.decision)) return null;
    this.pending = { prompt_hash: record.prompt_hash, decision: record.decision, taskSeen: false };
    if (opts.hasTask === false && record.decision !== "gsd_handoff") {
      const settled = buildRecord(this.pending, "refused", "no_task_tool");
      this.pending = undefined;
      return settled;
    }
    return null;
  }

  /** Mark that the model called `task` for the orchestrator. True when the call was the pending one. */
  noteTaskCall(input: unknown): boolean {
    if (this.pending === undefined || !targetsOrchestrator(input)) return false;
    this.pending.taskSeen = true;
    return true;
  }

  /** The guard blocked the orchestrator `task` call: dispatch was refused at the seam. */
  settleBlocked(): DispatchOutcomeRecord | null {
    if (this.pending === undefined) return null;
    const settled = buildRecord(this.pending, "refused", "task_blocked");
    this.pending = undefined;
    return settled;
  }

  /** The orchestrator `task` call settled in error before any plan reconciled. */
  settleTaskFailed(): DispatchOutcomeRecord | null {
    if (this.pending === undefined) return null;
    const settled = buildRecord(this.pending, "refused", "task_failed");
    this.pending = undefined;
    return settled;
  }

  /**
   * Close the pending dispatch at turn/session end. `existing` is the outcome already in the
   * stream for this prompt hash (e.g. an `engaged` record the plan tool appended from the
   * orchestrator's own session): when present the pending dispatch is already settled and
   * this returns null. Otherwise the outcome is `not-engaged`.
   */
  closeRecord(existing: DispatchOutcomeRecord | undefined): DispatchOutcomeRecord | null {
    if (this.pending === undefined) return null;
    const pending = this.pending;
    this.pending = undefined;
    if (existing !== undefined) return null;
    return buildRecord(pending, "not-engaged", pending.taskSeen ? "task_without_plan" : "no_task_call");
  }

  /** Drop the pending dispatch without recording (its outcome is already in the stream). */
  clear(): void {
    this.pending = undefined;
  }
}

/** Append one dispatch outcome record as one JSONL line under `dir` (one attempt; the caller swallows throws). */
export function appendDispatchOutcome(record: DispatchOutcomeRecord, dir: string): void {
  mkdirSync(dir, { recursive: true });
  appendFileSync(join(dir, "events.jsonl"), `${JSON.stringify(record)}\n`, "utf8");
}

/** The parsed records of `<dir>/events.jsonl`; a missing or unreadable file reads as empty. Never throws. */
export function readSwarmEvents(dir: string): Array<Record<string, unknown>> {
  try {
    const path = join(dir, "events.jsonl");
    if (!existsSync(path)) return [];
    const out: Array<Record<string, unknown>> = [];
    for (const line of readFileSync(path, "utf8").split("\n")) {
      if (!line.trim()) continue;
      try {
        const parsed: unknown = JSON.parse(line);
        if (isRecord(parsed)) out.push(parsed);
      } catch {
        // a torn tail line is skipped, never fatal
      }
    }
    return out;
  } catch {
    return [];
  }
}

/** The recorded outcome for one prompt hash, or undefined when the stream holds none. */
export function outcomeForHash(records: Array<Record<string, unknown>>, hash: string): DispatchOutcomeRecord | undefined {
  const found = records.find((r) => r.event === "engagement.outcome" && r.prompt_hash === hash);
  return found as unknown as DispatchOutcomeRecord | undefined;
}

/** Steered decision records in the stream that no outcome has settled yet, in stream order. */
function unsettledDecisions(records: Array<Record<string, unknown>>): Array<Record<string, unknown>> {
  const settled = new Set(
    records.filter((r) => r.event === "engagement.outcome" && typeof r.prompt_hash === "string").map((r) => r.prompt_hash),
  );
  return records.filter(
    (r) =>
      r.event === "engagement.decision" &&
      typeof r.prompt_hash === "string" &&
      STEERED.has(r.decision as EngagementDecision) &&
      !settled.has(r.prompt_hash),
  );
}

/**
 * Reconcile the orchestrator's first `swarm_plan` call against the stream in `dir`: settle the
 * unsettled steered decision whose prompt hash matches the plan brief (the steering makes the
 * brief the classified prompt text), falling back to the oldest unsettled decision when the
 * brief travelled as a signed envelope instead of the raw prompt. Appends and returns the
 * `engaged` record; returns null when no decision is waiting (a plan with no steered prompt
 * behind it records nothing). Later plans for an already-settled decision record nothing.
 */
export function settleEngagedFromPlan(dir: string, brief: string, correlationId: string): DispatchOutcomeRecord | null {
  const records = readSwarmEvents(dir);
  const candidates = unsettledDecisions(records);
  if (candidates.length === 0) return null;
  const hash = promptHash(brief);
  const exact = candidates.find((r) => r.prompt_hash === hash);
  const chosen = exact ?? candidates[0];
  if (chosen === undefined) return null;
  const record = buildRecord(
    { prompt_hash: String(chosen.prompt_hash), decision: chosen.decision as EngagementDecision, taskSeen: true },
    "engaged",
    "swarm_plan",
    { correlation_id: correlationId, match: exact !== undefined ? "prompt_hash" : "pending_decision" },
  );
  appendDispatchOutcome(record, dir);
  return record;
}

/**
 * Close a session's pending dispatch against the stream in `dir`: when an outcome for its
 * prompt hash is already recorded (the plan tool settled it from the orchestrator's session)
 * nothing is appended; otherwise the `not-engaged` record is appended. Returns the appended
 * record, or null when there was nothing to append.
 */
export function settleDispatchClose(tracker: DispatchOutcomeTracker, dir: string): DispatchOutcomeRecord | null {
  const hash = tracker.promptHash;
  if (hash === undefined) return null;
  const existing = outcomeForHash(readSwarmEvents(dir), hash);
  const record = tracker.closeRecord(existing);
  if (record !== null) appendDispatchOutcome(record, dir);
  return record;
}
