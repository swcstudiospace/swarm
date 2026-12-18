/** Phoenix control-plane trigger: project naming, opt-in configuration and the HTTP contract. */
import { describe, expect, test } from "bun:test";
import type { Bridge } from "../src/bridge.ts";
import { phoenixConfigured, phoenixMessageId, phoenixProjectName, triggerPhoenix } from "../src/phoenix.ts";
import { createSwarmExtension } from "../src/index.ts";
import { fakeCtx, fakePi, isolateEnv } from "./helpers.ts";

isolateEnv("SWARM_PHOENIX_URL", "SWARM_PHOENIX_TOKEN", "SWARM_CHILD", "SWARM_AGENT", "SWARM_ROOT", "SWARM_DIR");

interface Seen {
  method: string;
  path: string;
  auth: string | null;
  body: unknown;
}

function json(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

/** A loopback stub of the Phoenix API; the caller always stops it in a finally block. */
function startServer(opts: { openStatus?: number; submitStatus?: number; onMessages?: () => void; redirectOpen?: boolean } = {}) {
  const seen: Seen[] = [];
  const server = Bun.serve({
    hostname: "127.0.0.1",
    port: 0,
    async fetch(req) {
      const url = new URL(req.url);
      const text = await req.text();
      let body: unknown = null;
      if (text) {
        try {
          body = JSON.parse(text);
        } catch {
          body = text;
        }
      }
      seen.push({ method: req.method, path: url.pathname, auth: req.headers.get("authorization"), body });
      if (opts.redirectOpen && req.method === "POST" && url.pathname.endsWith("/threads")) {
        return new Response(null, { status: 302, headers: { location: "http://127.0.0.1:1/elsewhere" } });
      }
      if (req.method === "POST" && url.pathname.endsWith("/threads")) {
        const status = opts.openStatus ?? 201;
        return json(status === 201 ? { id: "swarm" } : { error: "E-CONFLICT: exists" }, status);
      }
      if (req.method === "POST" && url.pathname.endsWith("/messages")) {
        opts.onMessages?.();
        const status = opts.submitStatus ?? 202;
        return json(status === 202 ? { msg_id: "m", thread_id: "swarm", outcome: "Enqueued" } : { error: "boom" }, status);
      }
      return json({ error: "not found" }, 404);
    },
  });
  return { server, seen, url: `http://127.0.0.1:${server.port}` };
}

describe("phoenixProjectName", () => {
  test("uses the workspace basename and reduces unsafe characters", () => {
    expect(phoenixProjectName("/srv/repos/agent-swarm")).toBe("agent-swarm");
    expect(phoenixProjectName("/srv/repos/agent-swarm/")).toBe("agent-swarm");
    expect(phoenixProjectName("/tmp/My Project!!")).toBe("My-Project");
    expect(phoenixProjectName("proj_v1.2")).toBe("proj_v1.2");
  });

  test("falls back to default for empty and directory-token names", () => {
    expect(phoenixProjectName("")).toBe("default");
    expect(phoenixProjectName(".")).toBe("default");
    expect(phoenixProjectName("..")).toBe("default");
    expect(phoenixProjectName("///")).toBe("default");
    expect(phoenixProjectName("---")).toBe("default");
  });

  test("caps the name at 64 characters", () => {
    expect(phoenixProjectName("a".repeat(100))).toBe("a".repeat(64));
  });
});

describe("phoenixConfigured", () => {
  test("is true only for a non-empty SWARM_PHOENIX_URL", () => {
    expect(phoenixConfigured({})).toBe(false);
    expect(phoenixConfigured({ SWARM_PHOENIX_URL: "" })).toBe(false);
    expect(phoenixConfigured({ SWARM_PHOENIX_URL: "   " })).toBe(false);
    expect(phoenixConfigured({ SWARM_PHOENIX_URL: "http://127.0.0.1:4041" })).toBe(true);
  });
});

describe("triggerPhoenix", () => {
  test("skips without network when not configured", async () => {
    expect(await triggerPhoenix({ task: "build it" }, {})).toEqual({ ok: false, skipped: true });
    expect(await triggerPhoenix({ task: "build it" }, { SWARM_PHOENIX_URL: "  " })).toEqual({
      ok: false,
      skipped: true,
    });
  });

  test("refuses a non-loopback control-plane URL", async () => {
    const out = await triggerPhoenix({ task: "build it" }, { SWARM_PHOENIX_URL: "http://example.com:4041" });
    expect(out.ok).toBe(false);
    expect(out.error).toContain("loopback");
  });

  test("opens the thread, tolerates 409, and submits the trigger payload with the bearer token", async () => {
    const { server, seen, url } = startServer({ openStatus: 409 });
    try {
      const env = { SWARM_PHOENIX_URL: url, SWARM_PHOENIX_TOKEN: "tok" };
      const out = await triggerPhoenix({ task: "build the thing", workspace: "/tmp/my project", sessionId: "s1" }, env);
      expect(out).toMatchObject({ ok: true, status: 202 });
      expect(typeof out.correlation).toBe("string");
      expect(seen).toHaveLength(2);
      expect(seen[0]).toMatchObject({
        method: "POST",
        path: "/api/projects/my-project/threads",
        auth: "Bearer tok",
        body: { id: "swarm", subagent_type: "a01-orchestrator" },
      });
      expect(seen[1].method).toBe("POST");
      expect(seen[1].path).toBe("/api/projects/my-project/threads/swarm/messages");
      expect(seen[1].auth).toBe("Bearer tok");
      const body = seen[1].body as { msg_id: string; session_id: string; payload: string };
      expect(body.msg_id).toMatch(/^[0-9a-f]{32}$/);
      expect(body.session_id).toBe("s1");
      expect(JSON.parse(body.payload)).toEqual({ kind: "omp.trigger", task: "build the thing", workspace: "/tmp/my project" });
    } finally {
      server.stop(true);
    }
  });

  test("accepts a fresh 201 thread and omits Authorization without a token", async () => {
    const { server, seen, url } = startServer();
    try {
      const out = await triggerPhoenix({ task: "x", project: "explicit" }, { SWARM_PHOENIX_URL: url });
      expect(out).toMatchObject({ ok: true, status: 202 });
      expect(typeof out.correlation).toBe("string");
      expect(seen[0].path).toBe("/api/projects/explicit/threads");
      expect(seen[0].auth).toBeNull();
      expect(seen[1].auth).toBeNull();
    } finally {
      server.stop(true);
    }
  });

  test("returns ok false with status and error on a 500 open, never throws", async () => {
    const { server, url } = startServer({ openStatus: 500 });
    try {
      const out = await triggerPhoenix({ task: "x", workspace: "/tmp/w" }, { SWARM_PHOENIX_URL: url });
      expect(out.ok).toBe(false);
      expect(out.status).toBe(500);
      expect(out.error).toBe("E-CONFLICT: exists");
    } finally {
      server.stop(true);
    }
  });

  test("returns ok false with status and error on a 500 submit, never throws", async () => {
    const { server, seen, url } = startServer({ submitStatus: 500 });
    try {
      const out = await triggerPhoenix({ task: "x", workspace: "/tmp/w" }, { SWARM_PHOENIX_URL: url });
      expect(out.ok).toBe(false);
      expect(out.status).toBe(500);
      expect(out.error).toBe("boom");
      expect(seen).toHaveLength(2);
    } finally {
      server.stop(true);
    }
  });
});

describe("before_agent_start trigger", () => {
  test("steers the session and fires the Phoenix trigger without blocking the hook result", async () => {
    const submitted = Promise.withResolvers<void>();
    const { server, seen, url } = startServer({ onMessages: () => submitted.resolve() });
    process.env.SWARM_PHOENIX_URL = url;
    try {
      const bridge: Bridge = () => {
        throw new Error("the context hook must never reach the bridge");
      };
      const pi = fakePi();
      pi.load(createSwarmExtension({ bridge }));
      const result = pi.handler("before_agent_start")({ prompt: "implement the login endpoint", systemPrompt: [] }, fakeCtx("/nonexistent-phoenix-cwd")) as {
        systemPrompt?: string[];
      };
      expect(result?.systemPrompt?.length).toBeGreaterThan(0);
      await submitted.promise;
      expect(seen).toHaveLength(2);
      expect(seen[0].path).toBe("/api/projects/nonexistent-phoenix-cwd/threads");
      const body = seen[1].body as { payload: string };
      expect(JSON.parse(body.payload)).toMatchObject({ kind: "omp.trigger", task: "implement the login endpoint" });
    } finally {
      server.stop(true);
    }
  });
});

describe("triggerPhoenix explicit project validation", () => {
  test("dot-only explicit project names fall back to the workspace name", async () => {
    for (const bad of [".", ".."]) {
      const { server, seen, url } = startServer();
      try {
        const out = await triggerPhoenix({ task: "x", project: bad, workspace: "/tmp/proj" }, { SWARM_PHOENIX_URL: url });
        expect(out).toMatchObject({ ok: true, status: 202 });
        expect(typeof out.correlation).toBe("string");
        expect(seen[0].path).toBe("/api/projects/proj/threads");
      } finally {
        server.stop(true);
      }
    }
  });
});


describe("triggerPhoenix redirect safety", () => {
  test("does not follow a redirect from the control plane", async () => {
    const { server, seen, url } = startServer({ redirectOpen: true });
    try {
      const out = await triggerPhoenix({ task: "x" }, { SWARM_PHOENIX_URL: url });
      expect(out.ok).toBe(false);
      expect(out.status).toBe(302);
      expect(seen.length).toBe(1);
    } finally {
      server.stop(true);
    }
  });
});

describe("triggerPhoenix job-id idempotency", () => {
  test("reuses a deterministic message id for the same jobId and includes job_id in the payload", async () => {
    const { server, seen, url } = startServer();
    try {
      const env = { SWARM_PHOENIX_URL: url };
      const first = await triggerPhoenix({ task: "x", jobId: "job-42" }, env);
      const second = await triggerPhoenix({ task: "x", jobId: "job-42" }, env);
      expect(first).toEqual({ ok: true, status: 202, correlation: phoenixMessageId("job-42") });
      expect(second).toEqual({ ok: true, status: 202, correlation: phoenixMessageId("job-42") });
      const bodies = seen.filter((entry) => entry.path.endsWith("/messages")).map((entry) => entry.body as { msg_id: string; payload: string });
      expect(bodies).toHaveLength(2);
      expect(bodies[0].msg_id).toBe(bodies[1].msg_id);
      expect(bodies[0].msg_id).toBe(phoenixMessageId("job-42"));
      expect(JSON.parse(bodies[0].payload)).toMatchObject({ kind: "omp.trigger", task: "x", job_id: "job-42" });
    } finally {
      server.stop(true);
    }
  });

  test("different jobIds produce different message ids and no jobId omits job_id", async () => {
    expect(phoenixMessageId("job-a")).not.toBe(phoenixMessageId("job-b"));
    expect(phoenixMessageId("job-a")).toMatch(/^omp-[0-9a-f]{32}$/);
    const { server, seen, url } = startServer();
    try {
      const out = await triggerPhoenix({ task: "y" }, { SWARM_PHOENIX_URL: url });
      expect(out).toMatchObject({ ok: true, status: 202 });
      expect(typeof out.correlation).toBe("string");
      const body = seen.find((entry) => entry.path.endsWith("/messages"))!.body as { msg_id: string; payload: string };
      expect(body.msg_id.length).toBeGreaterThan(0);
      expect(body.msg_id.startsWith("omp-")).toBe(false);
      expect(JSON.parse(body.payload)).not.toHaveProperty("job_id");
    } finally {
      server.stop(true);
    }
  });
});
