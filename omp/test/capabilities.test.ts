import { describe, expect, test } from "bun:test";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import {
  CAPABILITY_SCHEMA,
  compareCapabilityManifests,
  defaultCapabilityManifestPaths,
  verifyCapabilityManifestAtStartup,
} from "../src/capabilities.ts";

const REPO_ROOT = resolve(import.meta.dir, "..", "..");

describe("capability manifest drift", () => {
  test("checked-in runtime and published manifests are byte-identical and valid", () => {
    const paths = defaultCapabilityManifestPaths(REPO_ROOT);
    const runtime = readFileSync(paths.runtime, "utf8");
    const published = readFileSync(paths.published, "utf8");
    expect(runtime).toBe(published);
    expect(JSON.parse(runtime).schema).toBe(CAPABILITY_SCHEMA);
    expect(compareCapabilityManifests(runtime, published)).toEqual({ ok: true });
    expect(() => verifyCapabilityManifestAtStartup({ repoRoot: REPO_ROOT })).not.toThrow();
  });

  test("drift, malformed JSON and wrong schema are refused", () => {
    const valid = JSON.stringify({ schema: CAPABILITY_SCHEMA, tools: [] });
    const drifted = JSON.stringify({ schema: CAPABILITY_SCHEMA, tools: [1] });
    expect(compareCapabilityManifests(valid, drifted)).toEqual({
      ok: false,
      reason: "published manifest drifted from the runtime manifest",
    });
    expect(compareCapabilityManifests(valid, "{oops").ok).toBe(false);
    expect(compareCapabilityManifests(valid, JSON.stringify({ schema: "other" }))).toEqual({
      ok: false,
      reason: `published schema must be ${CAPABILITY_SCHEMA}`,
    });
  });

  test("startup check throws on drift and skips when no runtime manifest exists", () => {
    const dir = mkdtempSync(join(tmpdir(), "cap-drift-"));
    try {
      const runtime = join(dir, "runtime.json");
      const published = join(dir, "published.json");
      writeFileSync(runtime, JSON.stringify({ schema: CAPABILITY_SCHEMA, tools: [] }));
      writeFileSync(published, JSON.stringify({ schema: CAPABILITY_SCHEMA, tools: ["drift"] }));
      expect(() => verifyCapabilityManifestAtStartup({ runtimePath: runtime, publishedPath: published })).toThrow(
        /capability manifest drift/,
      );
      writeFileSync(published, JSON.stringify({ schema: CAPABILITY_SCHEMA, tools: [] }));
      expect(() => verifyCapabilityManifestAtStartup({ runtimePath: runtime, publishedPath: published })).not.toThrow();
      rmSync(published);
      expect(() => verifyCapabilityManifestAtStartup({ runtimePath: runtime, publishedPath: published })).toThrow(
        /published manifest missing/,
      );
      rmSync(runtime);
      expect(() => verifyCapabilityManifestAtStartup({ runtimePath: runtime, publishedPath: published })).not.toThrow();
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
