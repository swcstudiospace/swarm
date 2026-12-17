import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { triggerPhoenix } from "../src/phoenix.ts";

interface FixtureCase {
  name: string;
  input: { task?: string; workspace?: string; project?: string; sessionId?: string; jobId?: string };
  env: Record<string, string>;
  expect: {
    project: string;
    session_id: string;
    subagent_type: string;
    payload: Record<string, string>;
    deterministic_msg_id: boolean;
    msg_id?: string;
  };
}
interface FixtureFile { schema: string; cases: FixtureCase[] }

const REPO_ROOT = resolve(import.meta.dir, "..", "..");
const FIXTURE = JSON.parse(readFileSync(join(REPO_ROOT, "tests/fixtures/omp/trigger_cases.json"), "utf8")) as FixtureFile;

describe("recorded Omp trigger fixtures (network denied)", () => {
  test("fixture file shape is recorded and complete", () => {
    expect(FIXTURE.schema).toBe("omp.trigger.fixtures.v1");
    expect(FIXTURE.cases.length).toBeGreaterThanOrEqual(2);
  });

  for (const fixture of FIXTURE.cases) {
    test(`replays ${fixture.name} against loopback only`, async () => {
      const seen: { path: string; auth: string | null; body: Record<string, unknown> }[] = [];
      const server = Bun.serve({
        hostname: "127.0.0.1",
        port: 0,
        fetch(req) {
          const url = new URL(req.url);
          const body = req.headers.get("content-length") === "0" ? {} : {};
          void body;
          return (async () => {
            const parsed = (await req.json().catch(() => ({}))) as Record<string, unknown>;
            seen.push({ path: url.pathname, auth: req.headers.get("authorization"), body: parsed });
            if (url.pathname.endsWith("/threads")) return Response.json({ id: "swarm" }, { status: 201 });
            if (url.pathname.endsWith("/messages")) {
              return Response.json({ msg_id: parsed.msg_id, thread_id: "swarm", outcome: "Enqueued" }, { status: 202 });
            }
            return Response.json({ error: "not found" }, { status: 404 });
          })();
        },
      });
      const realFetch = globalThis.fetch;
      // Network denied: any attempt to reach anything other than the loopback stub throws.
      globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
        const target = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        const host = new URL(target).hostname;
        if (host !== "127.0.0.1" && host !== "localhost") throw new Error(`network denied: ${target}`);
        return realFetch(input, init);
      }) as typeof fetch;
      try {
        const base = `http://127.0.0.1:${server.port}`;
        const env = { ...fixture.env, SWARM_PHOENIX_URL: base };
        const out = await triggerPhoenix(fixture.input, env);
        expect(out.ok).toBe(true);
        expect(out.status).toBe(202);
        expect(seen).toHaveLength(2);
        const [openCall, submitCall] = seen;
        expect(openCall.path).toBe(`/api/projects/${fixture.expect.project}/threads`);
        expect(openCall.body).toEqual({ id: "swarm", subagent_type: fixture.expect.subagent_type });
        expect(openCall.auth).toBe(fixture.env.SWARM_PHOENIX_TOKEN ? `Bearer ${fixture.env.SWARM_PHOENIX_TOKEN}` : null);
        expect(submitCall.path).toBe(`/api/projects/${fixture.expect.project}/threads/swarm/messages`);
        expect(submitCall.body.session_id).toBe(fixture.expect.session_id);
        expect(JSON.parse(String(submitCall.body.payload))).toEqual(fixture.expect.payload);
        const msgId = String(submitCall.body.msg_id);
        expect(out.correlation).toBe(msgId);
        if (fixture.expect.deterministic_msg_id) {
          expect(msgId).toBe(fixture.expect.msg_id ?? "");
        } else {
          expect(msgId.startsWith("omp-")).toBe(false);
        }
      } finally {
        globalThis.fetch = realFetch;
        server.stop(true);
      }
    });
  }
});
