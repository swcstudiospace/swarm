/**
 * Typed swarm tools. Each execute builds `--flag=value` argv and calls the injected Bridge exactly once;
 * Python decides state and signature validity; the assignment consumer also checks returned dispatch metadata.
 * D-01: every tool is hidden + essential, so only sessions whose agent frontmatter names it get it.
 * D-03: mutating tools refuse with E-POLICY in plan mode before any argv, file or bridge work.
 * WR-03: swarm_gate runs only the calling gate agent's own gate (GATE_AGENTS), E-POLICY otherwise.
 */
import { type Bridge, type BridgeResult, type Script, SwarmToolError, writeInputFile } from "./bridge.ts";
import { callingAgent, GATE_AGENTS, inPlanMode, sessionAgent } from "./context.ts";
import { ORCHESTRATOR, SWARM_SLUGS } from "./guard.ts";
import type { ExtensionContext, JsonSchema, ToolDefinition, ToolResult } from "./omp-api.ts";
import { gitToplevel } from "./paths.ts";

/**
 * Schema pattern for ids that become argv values and (task ids) file names: mirrors swarm/script_base.py
 * TASK_ID_RE + no "..", which python enforces (CR-01). Never dash-leading, so argparse never reads a flag.
 */
export const ID_PATTERN = "^(?!.*\\.\\.)[A-Za-z0-9][A-Za-z0-9._-]{0,127}$";
const ID = { type: "string", pattern: ID_PATTERN, minLength: 1 } as const;

/** The 14 Task Store states (swarm/taskstore.py:22-36 TaskState). */
const STATES = [
  "CREATED", "VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW", "CHANGES_REQUESTED",
  "APPROVED", "DONE", "BLOCKED", "FAILED", "RETRY", "ESCALATED", "CANCELLED",
] as const;

/** orch_plan.py choices: --pattern (PATTERNS only: `custom` needs --plan <path>, which no tool exposes), --risk-class
 * (taskstore.py GATES_BY_RISK), --priority. */
export const PATTERNS = ["feature", "hotfix", "dependency", "parallel"] as const;
export const RISK_CLASSES = ["low", "medium", "high"] as const;
const PRIORITIES = ["P0", "P1", "P2", "P3"] as const;

/** Gate → script (parity mirror of swarm/verdicts.py GATE_SCRIPTS; omp/test/gate.test.ts pins equal);
 * the script derives and signs the verdict. */
const GATE_SCRIPTS = { quality: "qa_gate", review: "rev_gate", security: "sec_gate", release: "rel_plan" } as const satisfies Record<string, Script>;
type Gate = keyof typeof GATE_SCRIPTS;
/** Every gate has its owner in GATE_AGENTS (context.ts), and nothing else. */
GATE_AGENTS satisfies Record<Gate, string>;

/** Finding severities (copied from swarm/gates.py:10 SEVERITIES); BLOCKING_SEVERITY = "major". */
const SEVERITIES = ["info", "minor", "major", "critical", "blocker"] as const;
/** qa_gate's own --timeout default (1800 s) plus a margin, so the bridge never kills a test run first. */
const QA_GATE_TIMEOUT_MS = (1800 + 60) * 1000;

/** A finding (swarm/gates.py make_finding fields). No verdict field anywhere: severities decide (D-09). */
const FINDING = {
  type: "object",
  properties: {
    severity: { type: "string", enum: SEVERITIES, description: "major, critical or blocker fails the target" },
    summary: { type: "string", minLength: 1, description: "What is wrong" },
    id: { type: "string" },
    kind: { type: "string", description: "e.g. semantic, security, functional" },
    evidence: { type: "string" },
    ac_ref: { type: ["string", "null"], description: "Acceptance criterion it violates" },
    owner_suggestion: { type: ["string", "null"], description: "Agent that should fix it, e.g. A05" },
    location: { type: ["string", "null"], description: "path:line" },
  },
  required: ["severity", "summary"],
  additionalProperties: false,
} as const;

type Details = Record<string, unknown>;

/** A registered swarm tool as omp sees it (params are the model's JSON, shaped by `parameters`). */
export type SwarmTool = ToolDefinition<Record<string, unknown>, Details>;

export type StatusParams = { correlation_id?: string };
export type PlanParams = {
  brief: string;
  pattern: (typeof PATTERNS)[number];
  risk_class: (typeof RISK_CLASSES)[number];
  prefix?: string;
  correlation_id?: string;
  priority?: (typeof PRIORITIES)[number];
  acceptance?: string[];
  dry_run?: boolean;
  /** Disjoint blast radii. Present on a parallel plan; also selects parallel when the pattern is feature. */
  slices?: Array<{ id: string; paths: string[]; agent?: string; capability?: string; title?: string; acceptance?: string[] }>;
};
export type IngestParams = { task_id: string; result: Record<string, unknown> };
export type AssignmentParams = { task_id: string; correlation_id: string };
export type Finding = { severity: (typeof SEVERITIES)[number]; summary: string } & Partial<
  Record<"id" | "kind" | "evidence", string> & Record<"ac_ref" | "owner_suggestion" | "location", string | null>
>;
export type GateParams = {
  gate: Gate;
  task_id: string;
  correlation_id: string;
  per_target_findings?: Record<string, Finding[]>;
  dry_run?: boolean;
};
export type TransitionParams = { task_id: string; state: (typeof STATES)[number]; reason: string; dry_run?: boolean };
/** One pinned contract artifact. digest is sha256:<64 lowercase hex>. uri is a repo-relative path, never a caller root. */
export type PinInput = { kind: string; uri: string; version: string; digest: string };
export type AmendChange = {
  task_id: string;
  pin_inputs: PinInput[];
  add_dependencies: string[];
  add_acceptance: string[];
};
export type AmendParams = { correlation_id: string; reason: string; changes: AmendChange[] };

const DIGEST_PATTERN = "^sha256:[0-9a-f]{64}$";
const PIN_INPUT = {
  type: "object",
  properties: {
    kind: { type: "string", minLength: 1, maxLength: 64, pattern: "^[A-Za-z][A-Za-z0-9._-]{0,63}$" },
    uri: {
      type: "string",
      minLength: 1,
      maxLength: 512,
      description: "Normalized repo-relative contract or document path. No scheme, absolute path, home, or traversal.",
    },
    version: { type: "string", minLength: 1, maxLength: 128 },
    digest: { type: "string", pattern: DIGEST_PATTERN, description: "sha256:<64 lowercase hex> of the artifact bytes" },
  },
  required: ["kind", "uri", "version", "digest"],
  additionalProperties: false,
} as const;
const AMEND_CHANGE = {
  type: "object",
  properties: {
    task_id: { ...ID, description: "Unleased nonterminal task in this correlation" },
    pin_inputs: { type: "array", maxItems: 32, items: PIN_INPUT },
    add_dependencies: { type: "array", maxItems: 32, items: { ...ID }, description: "Append-only dependency task ids" },
    add_acceptance: {
      type: "array",
      maxItems: 32,
      items: { type: "string", minLength: 1, maxLength: 4000 },
      description: "Append-only acceptance criteria",
    },
  },
  required: ["task_id", "pin_inputs", "add_dependencies", "add_acceptance"],
  additionalProperties: false,
} as const;

const AMEND_PARAM_KEYS = ["correlation_id", "reason", "changes"] as const;
const CHANGE_KEYS = ["task_id", "pin_inputs", "add_dependencies", "add_acceptance"] as const;
const PIN_KEYS = ["kind", "uri", "version", "digest"] as const;

function ownKeys(value: Record<string, unknown>, allowed: readonly string[]): boolean {
  return Object.keys(value).every((key) => allowed.includes(key));
}

/** Repo-relative contract path: no scheme, absolute, home, hidden, protected, or traversal segment. */
function repoRelativeUri(uri: string): boolean {
  if (uri.length < 1 || uri.length > 512 || uri.includes("\\") || uri.includes("\0") || uri.includes("://")) return false;
  if (uri.startsWith("/") || uri.startsWith("~") || uri.includes(":")) return false;
  const segments = uri.split("/");
  return segments.every((seg) => seg !== "" && seg !== "." && seg !== ".." && !seg.startsWith(".") && /^[A-Za-z0-9._-]+$/.test(seg));
}

/**
 * Rebuild one amendment batch from the fixed fields only. Extra keys, signing material, code, SQL, and
 * caller paths never reach argv. Empty arrays are legal; the batch must still change something.
 */
export function canonicalAmend(params: unknown): AmendParams {
  if (!isObject(params) || !ownKeys(params, AMEND_PARAM_KEYS)) {
    throw new SwarmToolError("E-INPUT", "swarm_amend accepts only correlation_id, reason, and changes");
  }
  const { correlation_id, reason, changes } = params;
  if (typeof correlation_id !== "string" || !new RegExp(ID_PATTERN).test(correlation_id)) {
    throw new SwarmToolError("E-INPUT", "swarm_amend requires a valid correlation_id");
  }
  if (typeof reason !== "string" || reason.trim() === "" || reason.length > 4000 || reason.includes("\0")) {
    throw new SwarmToolError("E-INPUT", "swarm_amend requires a non-empty reason");
  }
  if (!Array.isArray(changes) || changes.length < 1 || changes.length > 32) {
    throw new SwarmToolError("E-INPUT", "swarm_amend requires one to 32 changes");
  }
  const seen = new Set<string>();
  let actual = false;
  const rebuilt: AmendChange[] = [];
  for (const change of changes) {
    if (!isObject(change) || !ownKeys(change, CHANGE_KEYS)) {
      throw new SwarmToolError("E-INPUT", "each swarm_amend change accepts only task_id, pin_inputs, add_dependencies, add_acceptance");
    }
    const task_id = change.task_id;
    if (typeof task_id !== "string" || !new RegExp(ID_PATTERN).test(task_id) || seen.has(task_id)) {
      throw new SwarmToolError("E-INPUT", "each swarm_amend change requires a unique valid task_id");
    }
    seen.add(task_id);
    if (!Array.isArray(change.pin_inputs) || !Array.isArray(change.add_dependencies) || !Array.isArray(change.add_acceptance)) {
      throw new SwarmToolError("E-INPUT", "swarm_amend change arrays are required");
    }
    if (change.pin_inputs.length > 32 || change.add_dependencies.length > 32 || change.add_acceptance.length > 32) {
      throw new SwarmToolError("E-INPUT", "swarm_amend change arrays are limited to 32 items");
    }
    const pin_inputs: PinInput[] = [];
    for (const pin of change.pin_inputs) {
      if (!isObject(pin) || !ownKeys(pin, PIN_KEYS)) {
        throw new SwarmToolError("E-INPUT", "a pin_input accepts only kind, uri, version, and digest");
      }
      const { kind, uri, version, digest } = pin;
      if (typeof kind !== "string" || !/^[A-Za-z][A-Za-z0-9._-]{0,63}$/.test(kind)) {
        throw new SwarmToolError("E-INPUT", "pin_input.kind is not an allowed token");
      }
      if (typeof uri !== "string" || !repoRelativeUri(uri)) {
        throw new SwarmToolError("E-INPUT", "pin_input.uri must be a normalized repo-relative path");
      }
      if (typeof version !== "string" || version.length < 1 || version.length > 128 || /\s/.test(version) || version.includes("\0")) {
        throw new SwarmToolError("E-INPUT", "pin_input.version is not an allowed token");
      }
      if (typeof digest !== "string" || !new RegExp(DIGEST_PATTERN).test(digest)) {
        throw new SwarmToolError("E-INPUT", "pin_input.digest must be sha256:<64 lowercase hex>");
      }
      pin_inputs.push({ kind, uri, version, digest });
    }
    const add_dependencies: string[] = [];
    for (const dep of change.add_dependencies) {
      if (typeof dep !== "string" || !new RegExp(ID_PATTERN).test(dep)) {
        throw new SwarmToolError("E-INPUT", "add_dependencies entries must be task ids");
      }
      add_dependencies.push(dep);
    }
    const add_acceptance: string[] = [];
    for (const item of change.add_acceptance) {
      if (typeof item !== "string" || item.length < 1 || item.length > 4000 || item.includes("\0")) {
        throw new SwarmToolError("E-INPUT", "add_acceptance entries must be non-empty criteria");
      }
      add_acceptance.push(item);
    }
    if (pin_inputs.length > 0 || add_dependencies.length > 0 || add_acceptance.length > 0) actual = true;
    rebuilt.push({ task_id, pin_inputs, add_dependencies, add_acceptance });
  }
  if (!actual) throw new SwarmToolError("E-INPUT", "swarm_amend requires an actual change");
  return { correlation_id, reason, changes: rebuilt };
}

/** Full JSON on the tool text: a summary-only wrapper would hide amendment verification details. */
function amendResult(res: BridgeResult): ToolResult<Details> {
  const body = JSON.stringify(res.json);
  const summary = typeof res.json.summary === "string" ? res.json.summary : body;
  const text = res.exitCode === 1 ? `FAIL: ${summary}\n${body}` : body;
  return { content: [{ type: "text", text }], details: res.json };
}

interface ToolSpec<P> {
  name: string;
  label: string;
  description: string;
  parameters: JsonSchema;
  /** D-03: refused in plan mode before anything else runs. */
  mutating: boolean;
  run(toolCallId: string, params: P, signal: AbortSignal | undefined, ctx: ExtensionContext): Promise<ToolResult<Details>>;
}

/** D-01 registration shape plus the D-03 plan-mode refusal for mutating tools. */
function define<P>({ mutating, run, ...meta }: ToolSpec<P>): ToolDefinition<P, Details> {
  return {
    ...meta,
    // schemas reuse module constants (enums, FINDING); each session gets its own copy, so no mutable state is shared
    parameters: structuredClone(meta.parameters),
    hidden: true,
    loadMode: "essential",
    async execute(toolCallId, params, signal, _onUpdate, ctx) {
      if (mutating && inPlanMode(ctx)) {
        throw new SwarmToolError(
          "E-POLICY",
          `${meta.name} refused: omp is in plan mode (read-only), so the Task Store was not touched; ` +
            "leave plan mode to change it (swarm_status still works)",
        );
      }
      return run(toolCallId, params, signal, ctx);
    },
  };
}

/** `--root=<git toplevel of ctx.cwd>` (D-06); a cwd outside git is passed as-is. */
function rootArg(ctx: ExtensionContext): string {
  return `--root=${gitToplevel(ctx.cwd) ?? ctx.cwd}`;
}

/**
 * The orch_plan argv (shared by swarm_plan and `/swarm`, D-11: one convention). `--brief-text=` only: `--brief <path>`
 * would read any file, and `--plan` takes a model path (T-03-08).
 */
export function planArgs(ctx: ExtensionContext, params: PlanParams): string[] {
  const args = [rootArg(ctx), `--brief-text=${params.brief}`, `--pattern=${params.pattern}`, `--risk-class=${params.risk_class}`];
  if (params.prefix) args.push(`--prefix=${params.prefix}`);
  if (params.correlation_id) args.push(`--correlation-id=${params.correlation_id}`);
  if (params.priority) args.push(`--priority=${params.priority}`);
  for (const item of params.acceptance ?? []) args.push(`--acceptance=${item}`);
  if (params.slices?.length) args.push(`--slices-json=${JSON.stringify(params.slices)}`);
  if (params.dry_run) args.push("--dry-run");
  return args;
}

/** Exit 1 (status fail: a failing verdict, a release freeze) is data the agent must read, so it is returned with `FAIL:`. */
function toolResult(res: BridgeResult, extra: string[] = []): ToolResult<Details> {
  const summary = typeof res.json.summary === "string" ? res.json.summary : JSON.stringify(res.json);
  const text = [res.exitCode === 1 ? `FAIL: ${summary}` : summary, ...extra].join("\n");
  return { content: [{ type: "text", text }], details: res.json };
}
function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Python verifies the signature; this consumer refuses mismatched dispatch metadata or an unrelated prompt. */
function validAssignment(res: BridgeResult, params: AssignmentParams): boolean {
  const result = res.json;
  if (!isObject(result)) return false;
  if (res.exitCode !== 0 || result.status !== "ok" || result.assignment_verified !== true ||
      result.task_id !== params.task_id || result.correlation_id !== params.correlation_id ||
      typeof result.agent_slug !== "string" || !SWARM_SLUGS.includes(result.agent_slug) ||
      typeof result.prompt !== "string" || !isObject(result.assignment)) return false;
  const envelope = result.assignment;
  const payload = envelope.payload;
  if (envelope.type !== "task.assign" || envelope.schema !== "swarm.v1.task.assign" ||
      envelope.source !== "A01@runner" || envelope.correlation_id !== params.correlation_id ||
      typeof envelope.sig !== "string" || !/^(?:hmac|ed25519):.+$/.test(envelope.sig) ||
      typeof envelope.target !== "string" || result.agent_slug.split("-")[0].toUpperCase() !== envelope.target ||
      !isObject(payload) || payload.task_id !== params.task_id || payload.correlation_id !== params.correlation_id ||
      payload.agent_id !== envelope.target) return false;
  const embedded = /(?:^|\n)# task\.assign \(signed envelope\)\n```json\n([\s\S]*?)\n```/.exec(result.prompt);
  if (!embedded) return false;
  try {
    return JSON.stringify(JSON.parse(embedded[1])) === JSON.stringify(envelope);
  } catch {
    return false;
  }
}


export function buildTools(bridge: Bridge): SwarmTool[] {
  const status = define<StatusParams>({
    name: "swarm_status",
    label: "Swarm status",
    description:
      "List the swarm Task Store for a correlation (default: the latest): per task its state, agent, attempt, " +
      "ready flag, required gates and verdicts, plus counts, escalations and completion. The result also names " +
      "the absolute Task Store path (`db`, `swarm_dir`), which is identical from any cwd in the repo. Read-only.",
    parameters: {
      type: "object",
      properties: {
        correlation_id: { ...ID, description: "Correlation id of the plan to list (omit for the latest plan)" },
      },
      additionalProperties: false,
    },
    mutating: false,
    async run(_toolCallId, params, signal, ctx) {
      const args = [rootArg(ctx)];
      if (params.correlation_id) args.push(`--correlation-id=${params.correlation_id}`);
      const res = await bridge({ script: "orch_status", args, cwd: ctx.cwd, signal });
      return toolResult(res, typeof res.json.db === "string" ? [`db: ${res.json.db}`] : []);
    },
  });

  const assignment = define<AssignmentParams>({
    name: "swarm_assignment",
    label: "Swarm assignment",
    description:
      "Obtain the canonical verified signed task.assign envelope and exact specialist prompt for an existing " +
      "IN_PROGRESS leased task in this correlation. A01 only; refused in plan mode. Read-only Task Store access, " +
      "but grants dispatch authority. No caller-supplied envelope, agent, payload or signer input.",
    parameters: {
      type: "object",
      properties: {
        task_id: { ...ID, description: "Existing leased task id" },
        correlation_id: { ...ID, description: "The leased task's plan correlation id" },
      },
      required: ["task_id", "correlation_id"],
      additionalProperties: false,
    },
    mutating: false,
    async run(_toolCallId, params, signal, ctx) {
      // Direct execute callers must meet the same authority boundary as the tool_call guard.
      if (callingAgent(ctx) !== ORCHESTRATOR || inPlanMode(ctx)) {
        throw new SwarmToolError("E-POLICY", "swarm_assignment refused: only A01 outside plan mode may obtain dispatch authority");
      }
      if (!isObject(params) || Object.keys(params).some((key) => key !== "task_id" && key !== "correlation_id") ||
          typeof params.task_id !== "string" || !new RegExp(ID_PATTERN).test(params.task_id) ||
          typeof params.correlation_id !== "string" || !new RegExp(ID_PATTERN).test(params.correlation_id)) {
        throw new SwarmToolError("E-INPUT", "swarm_assignment requires only valid task_id and correlation_id");
      }
      let res: BridgeResult;
      try {
        res = await bridge({
          script: "orch_assign",
          args: [rootArg(ctx), `--task-id=${params.task_id}`, `--correlation-id=${params.correlation_id}`],
          cwd: ctx.cwd,
          signal,
        });
      } catch (error) {
        // Never forward a failed child's stdout, stderr or details: they may contain invalid authority material.
        throw new SwarmToolError(
          error instanceof SwarmToolError ? error.code : "E-INTERNAL",
          "swarm_assignment failed: canonical assignment unavailable",
        );
      }
      if (!validAssignment(res, params)) {
        throw new SwarmToolError("E-CONTRACT", "swarm_assignment refused: invalid canonical assignment response");
      }
      return { content: [{ type: "text", text: res.json.prompt as string }], details: res.json };
    },
  });

  const plan = define<PlanParams>({
    name: "swarm_plan",
    label: "Swarm plan",
    description:
      "Plan a swarm run from a brief (A01): creates the pattern's task DAG in the Task Store (PLANNED, gates " +
      "derived from the risk class) under one correlation id. Re-running with the same brief, pattern, risk class, " +
      "priority, acceptance and correlation_id reuses the existing plan (`reused: true`) instead of duplicating it. " +
      "dry_run lists the tasks that would be created without writing.",
    parameters: {
      type: "object",
      properties: {
        brief: { type: "string", minLength: 1, description: "The brief text (not a path)" },
        pattern: {
          type: "string",
          enum: PATTERNS,
          description:
            "DAG pattern: feature (13 tasks), hotfix (8), dependency (8), parallel (one lane per slices[] entry, then one Greptile review). parallel requires slices.",
        },
        slices: {
          type: "array",
          minItems: 2,
          description: "Disjoint blast radii for pattern parallel. The same agent may own more than one slice. Paths must not overlap.",
          items: {
            type: "object",
            properties: {
              id: { type: "string", pattern: "^[a-z][a-z0-9-]{0,31}$" },
              paths: { type: "array", items: { type: "string", minLength: 1 }, minItems: 1 },
              agent: { type: "string", description: "Implementer id or slug, for example A05. Omit only when capability names an implementer." },
              capability: { type: "string" },
              title: { type: "string" },
              acceptance: { type: "array", items: { type: "string", minLength: 1 } },
            },
            required: ["id", "paths"],
            additionalProperties: false,
          },
        },
        risk_class: { type: "string", enum: RISK_CLASSES, description: "Decides the required gates per task" },
        prefix: { ...ID, description: "Task id prefix (default: T + 4 hex of the correlation id)" },
        correlation_id: { ...ID, description: "Correlation id (default: a new uuid); reuse it to make a re-run idempotent" },
        priority: { type: "string", enum: PRIORITIES, description: "Task priority (default P2)" },
        acceptance: { type: "array", items: { type: "string", minLength: 1 }, description: "Acceptance criteria" },
        dry_run: { type: "boolean", description: "List the tasks that would be created without writing" },
      },
      required: ["brief", "pattern", "risk_class"],
      additionalProperties: false,
    },
    mutating: true,
    async run(_toolCallId, params, signal, ctx) {
      return toolResult(await bridge({ script: "orch_plan", args: planArgs(ctx, params), cwd: ctx.cwd, signal }));
    },
  });

  const ingest = define<IngestParams>({
    name: "swarm_ingest",
    label: "Swarm ingest",
    description:
      "Ingest an agent's task.result v1 object for a leased task (A01): the same result path the headless runner " +
      "uses, so the task moves to the result's state (e.g. IN_REVIEW) and the DAG is reconciled. The result is " +
      "validated by python against the task.result v1 contract: required task_id and state " +
      "(IN_PROGRESS | IN_REVIEW | FAILED | BLOCKED), optional outputs, metrics, summary_md, needs, error, verdicts, gate.",
    parameters: {
      type: "object",
      properties: {
        task_id: { ...ID, description: "Task the result belongs to" },
        result: { type: "object", description: "A task.result v1 object (validated by python, not here)" },
      },
      required: ["task_id", "result"],
      additionalProperties: false,
    },
    mutating: true,
    async run(toolCallId, params, signal, ctx) {
      // D-05: --ingest takes a path, so the bridge writes the object under SWARM_DIR/results (never a model path)
      const file = writeInputFile(ctx.cwd, "ingest", toolCallId, params.result);
      const args = [rootArg(ctx), `--task-id=${params.task_id}`, `--ingest=${file}`];
      return toolResult(await bridge({ script: "orch_status", args, cwd: ctx.cwd, signal }));
    },
  });

  const transition = define<TransitionParams>({
    name: "swarm_transition",
    label: "Swarm transition",
    description:
      "Move one Task Store task to a new state along the legal state machine (A01 only), e.g. lease a ready task " +
      "PLANNED → CLAIMED → IN_PROGRESS. An illegal transition fails with E-CONTRACT and leaves the task unchanged. " +
      "Every transition is audited with the reason. dry_run reports the transition without writing.",
    parameters: {
      type: "object",
      properties: {
        task_id: { ...ID, description: "Task id to transition" },
        state: { type: "string", enum: STATES, description: "Target state" },
        reason: { type: "string", minLength: 1, description: "Why (recorded in the task's audit history)" },
        dry_run: { type: "boolean", description: "Report the transition without writing" },
      },
      required: ["task_id", "state", "reason"],
      additionalProperties: false,
    },
    mutating: true,
    async run(_toolCallId, params, signal, ctx) {
      // --transition takes two space-form values (nargs=2): the schema forbids a dash-leading id and enumerates state
      const args = [rootArg(ctx), "--transition", params.task_id, params.state, `--reason=${params.reason}`];
      if (params.dry_run) args.push("--dry-run");
      return toolResult(await bridge({ script: "orch_status", args, cwd: ctx.cwd, signal }));
    },
  });

  const amend = define<AmendParams>({
    name: "swarm_amend",
    label: "Swarm amend",
    description:
      "Amend unleased nonterminal tasks in one correlation (A01 only): append dependencies and acceptance " +
      "criteria and pin repo-relative contract artifacts. Required arrays may be empty, but the batch must " +
      "change something. Does not change task id, state, attempt, agent, capability, risk, budget, or gates. " +
      "Refused in plan mode and for every caller except A01. No caller path, code, SQL, signature, or root.",
    parameters: {
      type: "object",
      properties: {
        correlation_id: { ...ID, description: "Exact correlation whose unleased tasks are amended" },
        reason: { type: "string", minLength: 1, maxLength: 4000, description: "Audit reason recorded with the amendment" },
        changes: {
          type: "array",
          minItems: 1,
          maxItems: 32,
          items: AMEND_CHANGE,
          description: "Batch applied atomically. Each change lists task_id plus the three required arrays.",
        },
      },
      required: ["correlation_id", "reason", "changes"],
      additionalProperties: false,
    },
    mutating: true,
    async run(_toolCallId, params, signal, ctx) {
      const session = sessionAgent(ctx);
      if (callingAgent(ctx) !== ORCHESTRATOR || inPlanMode(ctx) || session.restricted) {
        throw new SwarmToolError("E-POLICY", "swarm_amend refused: only A01 outside plan mode may amend tasks");
      }
      const batch = canonicalAmend(params);
      const args = [
        rootArg(ctx),
        `--correlation-id=${batch.correlation_id}`,
        `--reason=${batch.reason}`,
        `--changes-json=${JSON.stringify(batch.changes)}`,
      ];
      return amendResult(await bridge({ script: "orch_amend", args, cwd: ctx.cwd, signal }));
    },
  });

  const gate = define<GateParams>({
    name: "swarm_gate",
    label: "Swarm gate",
    description:
      "Run your gate script for a leased (IN_PROGRESS) gate task: quality → qa_gate, review → rev_gate, " +
      "security → sec_gate, release → rel_plan. The script derives the verdict from findings, signs it and records " +
      "one verdict row per target of the gate task; you never state a verdict. Review, quality and security: " +
      "per_target_findings maps each target task id to your findings for it; the script's own findings are added to " +
      "every target (review: a target you omit gets every finding; quality and security: only the script's); a key " +
      "that is not a target of the gate task is refused (E-INPUT). " +
      "To fail a target, include at least " +
      "one finding of severity major or higher (major, critical or blocker); minor and info findings pass. " +
      "A failing verdict is returned as text starting `FAIL:`, not as an error. Call this before swarm_ingest of " +
      "the gate task's result.",
    parameters: {
      type: "object",
      properties: {
        gate: { type: "string", enum: Object.keys(GATE_SCRIPTS), description: "Which gate you run" },
        task_id: { ...ID, description: "Your leased gate task id (its notes name the targets)" },
        correlation_id: { ...ID, description: "The gate task's correlation id" },
        per_target_findings: {
          type: "object",
          additionalProperties: { type: "array", items: FINDING },
          description:
            "review, quality and security gates: {target task id: [finding]}. To fail a target include at least " +
            "one finding of severity major, critical or blocker; an empty list adds nothing to it.",
        },
        dry_run: { type: "boolean", description: "Canned dry-run verdict (per_target_findings is ignored)" },
      },
      required: ["gate", "task_id", "correlation_id"],
      additionalProperties: false,
    },
    mutating: true,
    async run(toolCallId, params, signal, ctx) {
      const script = GATE_SCRIPTS[params.gate];
      if (!script) throw new SwarmToolError("E-INPUT", `unknown gate ${JSON.stringify(params.gate)}`);
      const agent = callingAgent(ctx);
      if (agent !== GATE_AGENTS[params.gate]) {
        throw new SwarmToolError(
          "E-POLICY",
          `swarm_gate refused: the ${params.gate} gate is run only by ${GATE_AGENTS[params.gate]}, ` +
            `not ${agent === undefined ? "an unidentified session" : JSON.stringify(agent)}`,
        );
      }
      if (params.per_target_findings !== undefined && params.gate === "release") {
        throw new SwarmToolError("E-INPUT", "per_target_findings is not accepted by the release gate");
      }
      // argv from whitelisted fields only: extra model keys (e.g. a forged verdict) never reach python (T-03-06)
      const args = [rootArg(ctx), `--task-id=${params.task_id}`, `--correlation-id=${params.correlation_id}`];
      if (params.per_target_findings !== undefined) {
        args.push(`--per-target-findings=${writeInputFile(ctx.cwd, "findings", toolCallId, params.per_target_findings)}`);
      }
      if (params.dry_run) args.push("--dry-run");
      const timeoutMs = params.gate === "quality" ? QA_GATE_TIMEOUT_MS : undefined;
      return toolResult(await bridge({ script, args, cwd: ctx.cwd, signal, timeoutMs }));
    },
  });

  return [status, plan, assignment, ingest, transition, amend, gate];
}
