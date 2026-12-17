/**
 * Capability manifest drift check: the published Omp manifest (`omp/capability-manifest.json`)
 * must be byte-identical to the runtime manifest (`docs/capability-manifest.json`). Drift fails
 * extension startup when a runtime manifest is present in the checkout.
 */
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const CAPABILITY_SCHEMA = "swarm.capability-manifest.v1";

export interface ManifestCheck {
  ok: boolean;
  reason?: string;
}

function manifestSchema(text: string): { schema?: unknown } | string {
  try {
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return "manifest is not a JSON object";
    return parsed as { schema?: unknown };
  } catch {
    return "manifest is not valid JSON";
  }
}

/** Compares runtime and published manifest texts; byte equality plus schema validation. */
export function compareCapabilityManifests(runtimeText: string, publishedText: string): ManifestCheck {
  const runtime = manifestSchema(runtimeText);
  if (typeof runtime === "string") return { ok: false, reason: `runtime ${runtime}` };
  const published = manifestSchema(publishedText);
  if (typeof published === "string") return { ok: false, reason: `published ${published}` };
  if (runtime.schema !== CAPABILITY_SCHEMA) return { ok: false, reason: `runtime schema must be ${CAPABILITY_SCHEMA}` };
  if (published.schema !== CAPABILITY_SCHEMA) return { ok: false, reason: `published schema must be ${CAPABILITY_SCHEMA}` };
  if (runtimeText !== publishedText) return { ok: false, reason: "published manifest drifted from the runtime manifest" };
  return { ok: true };
}

export interface CapabilityManifestPaths {
  runtime: string;
  published: string;
}

/** Default manifest paths relative to the repository root that holds `omp/` and `docs/`. */
export function defaultCapabilityManifestPaths(
  repoRoot: string = resolve(dirname(fileURLToPath(import.meta.url)), "..", ".."),
): CapabilityManifestPaths {
  return {
    runtime: resolve(repoRoot, "docs", "capability-manifest.json"),
    published: resolve(repoRoot, "omp", "capability-manifest.json"),
  };
}

/** Throws when the published manifest drifts from the runtime manifest (startup fail-closed). */
export function verifyCapabilityManifestAtStartup(opts: {
  runtimePath?: string;
  publishedPath?: string;
  repoRoot?: string;
} = {}): void {
  const defaults = defaultCapabilityManifestPaths(opts.repoRoot);
  const runtimePath = opts.runtimePath ?? defaults.runtime;
  const publishedPath = opts.publishedPath ?? defaults.published;
  if (!existsSync(runtimePath)) return;
  if (!existsSync(publishedPath)) {
    throw new Error(`capability manifest drift: published manifest missing at ${publishedPath}`);
  }
  const check = compareCapabilityManifests(
    readFileSync(runtimePath, "utf8"),
    readFileSync(publishedPath, "utf8"),
  );
  if (!check.ok) throw new Error(`capability manifest drift: ${check.reason}`);
}
