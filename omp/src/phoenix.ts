/**
 * Best-effort trigger for the Elixir/Phoenix Swarm control plane (`elixir/swarm_control`).
 *
 * The control plane is opt-in: nothing is sent unless `SWARM_PHOENIX_URL` is set (a loopback http
 * URL). Callers fire `triggerPhoenix` without awaiting, so a missing or failing control plane can
 * never change a hook result or `/swarm`'s outcome. The trigger opens the project's `swarm` thread
 * (an existing thread's 409 is success) and submits one `omp.trigger` message ticket.
 */
import { createHash, randomUUID } from "node:crypto";
import { basename } from "node:path";

export interface PhoenixTriggerInput {
  project?: string;
  task?: string;
  sessionId?: string;
  workspace?: string;
  subagentType?: string;
  /** Omp job id; repeated triggers for the same id reuse a deterministic message id (idempotent). */
  jobId?: string;
}

/** Deterministic message id for an Omp job id (sha256 prefix), else a random UUID hex string. */
export function phoenixMessageId(jobId?: string): string {
  const trimmed = (jobId ?? "").trim();
  if (!trimmed) return randomUUID().replaceAll("-", "");
  const digest = createHash("sha256").update(`omp.trigger:${trimmed}`).digest("hex");
  return `omp-${digest.slice(0, 32)}`;
}

export interface PhoenixTriggerResult {
  ok: boolean;
  skipped?: boolean;
  status?: number;
  error?: string;
  /** Synchronous correlation id: the message id submitted to the thread (deterministic for jobId). */
  correlation?: string;
}

const MAX_PROJECT_NAME = 64;
const REQUEST_TIMEOUT_MS = 2000;
const THREAD_ID = "swarm";
const DEFAULT_SUBAGENT_TYPE = "a01-orchestrator";

/** True when the Phoenix control plane is configured for this process (`SWARM_PHOENIX_URL` non-empty). */
export function phoenixConfigured(env: Record<string, string | undefined> = process.env): boolean {
  const url = env.SWARM_PHOENIX_URL;
  return typeof url === "string" && url.trim() !== "";
}

/** Characters outside the control plane's project-name alphabet collapse to a single `-`. */
function cleanProject(raw: string): string {
  return raw
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, MAX_PROJECT_NAME)
    .replace(/^-+|-+$/g, "");
}

/** An explicit project name, cleaned; "." and ".." are unusable and fall back. */
function explicitProject(raw: string): string {
  const cleaned = cleanProject(raw);
  return !cleaned || cleaned === "." || cleaned === ".." ? "" : cleaned;
}

/**
 * A stable project name for a workspace: the directory basename reduced to `[A-Za-z0-9._-]`,
 * trimmed of `-`, capped at 64 characters, and `"default"` when nothing usable remains.
 */
export function phoenixProjectName(workspace: string): string {
  const raw = typeof workspace === "string" ? workspace : "";
  const withoutTrailing = raw.replace(/[\\/]+$/, "");
  const base = basename(withoutTrailing || raw);
  const cleaned = cleanProject(base);
  return !cleaned || cleaned === "." || cleaned === ".." ? "default" : cleaned;
}

/** The calling session's id, or `"omp"` when the host does not expose one. */
export function phoenixSessionId(manager: { getSessionId?(): unknown } | undefined): string {
  try {
    const id = manager?.getSessionId?.();
    if (typeof id === "string" && id.trim()) return id.trim();
  } catch {
    // optional host call: fall through to the default
  }
  return "omp";
}

/** The loopback http URL, or undefined for anything else (the control plane is loopback-only). */
function loopbackUrl(raw: string): URL | undefined {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return undefined;
  }
  if (url.protocol !== "http:") return undefined;
  const host = url.hostname.replace(/^\[|\]$/g, "");
  if (host === "localhost" || host === "::1" || /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host)) return url;
  return undefined;
}

async function errorText(response: Response): Promise<string> {
  try {
    const text = await response.text();
    if (!text) return `HTTP ${response.status}`;
    try {
      const parsed = JSON.parse(text) as { error?: unknown };
      if (typeof parsed?.error === "string" && parsed.error) return parsed.error;
    } catch {
      // not a JSON error body
    }
    return text.slice(0, 200);
  } catch {
    return `HTTP ${response.status}`;
  }
}

/**
 * Opens the project's thread (tolerating 409) and submits one message ticket.
 *
 * Returns `{ok: false, skipped: true}` without any network call when `SWARM_PHOENIX_URL` is unset.
 * Never throws: transport failures, timeouts and non-2xx answers become `{ok: false, status?, error}`.
 */
export async function triggerPhoenix(
  input: PhoenixTriggerInput = {},
  env: Record<string, string | undefined> = process.env,
): Promise<PhoenixTriggerResult> {
  if (!phoenixConfigured(env)) return { ok: false, skipped: true };
  try {
    const url = loopbackUrl((env.SWARM_PHOENIX_URL ?? "").trim());
    if (!url) return { ok: false, error: "SWARM_PHOENIX_URL must be a loopback http URL" };
    const base = url.toString().replace(/\/+$/, "");
    const project = explicitProject((input.project ?? "").trim()) || phoenixProjectName(input.workspace ?? "");
    const sessionId = (input.sessionId ?? "").trim() || "omp";
    const subagentType = (input.subagentType ?? "").trim() || DEFAULT_SUBAGENT_TYPE;
    const msgId = phoenixMessageId(input.jobId);
    const token = (env.SWARM_PHOENIX_TOKEN ?? "").trim();
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (token) headers.Authorization = `Bearer ${token}`;
    const projectPath = `${base}/api/projects/${encodeURIComponent(project)}`;

    const open = await fetch(`${projectPath}/threads`, {
      method: "POST",
      headers,
      body: JSON.stringify({ id: THREAD_ID, subagent_type: subagentType }),
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    if (open.status !== 201 && open.status !== 409) {
      return { ok: false, status: open.status, error: await errorText(open) };
    }

    const jobId = (input.jobId ?? "").trim();
    const payloadBody: Record<string, string> = {
      kind: "omp.trigger",
      task: input.task ?? "",
      workspace: input.workspace ?? "",
    };
    if (jobId) payloadBody.job_id = jobId;
    const payload = JSON.stringify(payloadBody);
    const submit = await fetch(`${projectPath}/threads/${encodeURIComponent(THREAD_ID)}/messages`, {
      method: "POST",
      headers,
      body: JSON.stringify({ msg_id: msgId, session_id: sessionId, payload }),
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    if (submit.status !== 202 && submit.status !== 200) {
      return { ok: false, status: submit.status, error: await errorText(submit) };
    }
    return { ok: true, status: submit.status, correlation: msgId };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}
