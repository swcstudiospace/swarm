// Component tests for T74c2-fe: API-GsdQualityGate 1.2.0 client binding and
// the five Graph Engineering specialization screens (docs/design/ux-spec-t74c2.md).
// Run: node --test web/graph-engineering-t74c2.test.mjs
// Graph node/edge reuse inventory: contracts/graph-reuse.json (single-writer core + file-disjoint ownership).

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

import { ContractError, OPERATIONS, createQualityGateClient } from "./src/api.mjs";
import {
  SCREENS,
  STATES,
  esc,
  renderScreen,
} from "./src/screens.mjs";
import { COMPONENT_CATALOG } from "./src/stories.mjs";

const SPEC_STATES = ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"];
const NEW_SCREENS = [
  "SCR-graph-decomposition",
  "SCR-capability-inventory",
  "SCR-parity-verification",
  "SCR-orchestration-trace",
  "SCR-upgrade-quality",
];

function fakeFetch(body, status = 200) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url, init });
    return { ok: status < 300, status, json: async () => body };
  };
  fn.calls = calls;
  return fn;
}

// --- Contract client binding (api.contract 1.5.0, 36 operations) ---

test("client binds all 36 operations: 6 retained 1.0.0 plus 6 added 1.1.0 plus 6 added 1.2.0 plus 6 added 1.3.0 plus 6 added 1.4.0 plus 6 added 1.5.0", () => {
  assert.equal(OPERATIONS.length, 36);
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl: fakeFetch({}) });
  for (const op of OPERATIONS) assert.equal(typeof client[op], "function", op);
});

test("validateGraph GETs /graph/validation and returns the validated body", async () => {
  const fetchImpl = fakeFetch({ subtasks: 10, predecessor_links: 12, cycles: 0, dangling_links: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.validateGraph();
  assert.equal(fetchImpl.calls.length, 1);
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/graph/validation");
  assert.equal(fetchImpl.calls[0].init.method, "GET");
  assert.equal(body.subtasks, 10);
  assert.equal(body.predecessor_links, 12);
});

test("getParityCoverage returns full 376-entry coverage with zero divergences", async () => {
  const fetchImpl = fakeFetch({ entries: 376, divergence_cases: 0, retry_samples: 10, retry_median_divergence_ms: 0, secret_leaks: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.getParityCoverage();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/graph/parity/coverage");
  assert.equal(body.entries, 376);
  assert.equal(body.secret_leaks, 0);
});

test("computeReadyOrder POSTs JSON and enforces required fields", async () => {
  const fetchImpl = fakeFetch({ nodes: 5, start_node: "sub-1", violations: 0, p95_ms: 42 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  await client.computeReadyOrder({ subtasks: 10 });
  const call = fetchImpl.calls[0];
  assert.equal(call.url, "http://x/v1/graph/order");
  assert.equal(call.init.method, "POST");
  assert.equal(call.init.headers["content-type"], "application/json");
  assert.equal(call.init.body, JSON.stringify({ subtasks: 10 }));
});

test("submitOrchestrate POSTs to /graph/orchestrate", async () => {
  const fetchImpl = fakeFetch({ correlation_id: "74c21365", task_id: "T74c2-fe", record_count: 3 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.submitOrchestrate({ request: "ultrathink orchestrate" });
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/graph/orchestrate");
  assert.equal(fetchImpl.calls[0].init.method, "POST");
  assert.equal(body.record_count, 3);
});

test("missing required response field fails closed with E-CONTRACT", async () => {
  const client = createQualityGateClient({
    baseUrl: "http://x/v1",
    fetchImpl: fakeFetch({ principal_total: 394, native_symbols: 18, gaps: 376, agents: 30 }),
  });
  await assert.rejects(client.getBindings(), (err) => err instanceof ContractError && err.code === "E-CONTRACT");
});

// --- State parity with ux.spec ---

test("exported states equal the ux.spec state list exactly", () => {
  assert.deepEqual(STATES, SPEC_STATES);
  for (const id of NEW_SCREENS) assert.ok(SCREENS.includes(id), id);
});

test("every new screen renders all six states without throwing", () => {
  for (const id of NEW_SCREENS) {
    for (const state of SPEC_STATES) {
      const html = renderScreen(id, state, {});
      assert.match(html, /<h1>/, `${id}/${state} must render an h1`);
      assert.equal((html.match(/<h1>/g) ?? []).length, 1, `${id}/${state} must render exactly one h1`);
      assert.match(html, /<h2 /, `${id}/${state} must render h2 sections`);
      // no positive tabindex anywhere (focus order is DOM order per spec)
      assert.doesNotMatch(html, /tabindex="[1-9]/, `${id}/${state} must not use positive tabindex`);
    }
  }
});

test("state blocks render for loading, both errors, empty and success", () => {
  assert.match(renderScreen("SCR-graph-decomposition", "loading", {}), /Loading/);
  assert.match(renderScreen("SCR-graph-decomposition", "error.network", {}), /Network error/);
  assert.match(renderScreen("SCR-graph-decomposition", "error.validation", {}), /Validation error/);
  assert.match(renderScreen("SCR-graph-decomposition", "empty.no-results", {}), /No results yet/);
  assert.match(renderScreen("SCR-graph-decomposition", "success", {}), /All green/);
});

test("unknown screen and unknown state throw (fail closed)", () => {
  assert.throws(() => renderScreen("SCR-nope", "default", {}), /unknown screen/);
  assert.throws(() => renderScreen("SCR-graph-decomposition", "weird", {}), /unknown state/);
});

// --- Per-screen spec content ---

test("graph decomposition shows the 10/12 summary, subtask rows, ready order and worker cap", () => {
  const html = renderScreen("SCR-graph-decomposition", "default", {
    validation: { subtasks: 10, predecessor_links: 12, cycles: 0, dangling_links: 0 },
    subtasks: [
      { id: "sub-1", predecessors: [], status: "queued" },
      { id: "sub-2", predecessors: ["sub-1"], status: "running" },
    ],
    readyOrder: { nodes: 5, start_node: "sub-1", violations: 0, p95_ms: 42 },
  });
  assert.match(html, /1 assignment: 10 subtasks, 12 predecessor links, 0 cycles, 0 dangling links/);
  assert.match(html, /sub-2/);
  assert.match(html, /Up to 30 concurrent workers; only ready subtasks run/);
  assert.match(html, /Ready order: 5 nodes, start: sub-1, 0 violations, p95 42 ms \(budget 100 ms\)/);
  assert.match(html, /Engine: python \(default\)/);
  assert.match(html, /View evidence/);
});

test("capability inventory shows the 394/18/376 summary and agent coverage", () => {
  const html = renderScreen("SCR-capability-inventory", "default", {
    bindings: { principal_total: 394, native_symbols: 18, gaps: 376, agents: 30, uncounted: 0, missing_agents: 0 },
    rows: [{ capability: "fe_graph_decomposition", owner: "A06", coverage: "bound" }],
    agentRows: [{ agent: "A06", coverage: "bound" }],
  });
  assert.match(html, /394 principal entries/);
  assert.match(html, /18 bound to both engines/);
  assert.match(html, /376 gaps/);
  assert.match(html, /0 uncounted/);
  assert.match(html, /30 agents, 0 missing agents/);
  assert.match(html, /Engine: python \(default\)/);
  assert.match(html, /fe_graph_decomposition/);
  assert.match(html, /View evidence/);
});

test("parity verification shows 376 runs, retry timing, and keeps secret spans redacted [contracts/graph-reuse.json SCR-parity-verification]", () => {
  const canary = "CANARY-SECRET-SPAN-VALUE";
  const html = renderScreen("SCR-parity-verification", "default", {
    coverage: { entries: 376, divergence_cases: 0, retry_samples: 10, retry_median_divergence_ms: 0, secret_leaks: 0 },
    rows: [{ capability: "fe_capability_inventory", python: "pass", rust: "pass", match: "identical" }],
    secretSpan: canary, // unknown prop: the renderer must ignore it (NFR-S3)
  });
  assert.match(html, /376 runs/);
  assert.match(html, /0 divergences/);
  assert.match(html, /median diff 0 ms/);
  assert.match(html, /10 samples per engine, median delay difference: 0 ms/);
  assert.match(html, /0 secret-span leaks across 376 entries/);
  assert.match(html, /redacted/);
  assert.match(html, /View parity details/);
  assert.doesNotMatch(html, /CANARY/);
});

test("orchestration trace shows the request strip, three records and unchanged ids [contracts/graph-reuse.json SCR-orchestration-trace]", () => {
  const html = renderScreen("SCR-orchestration-trace", "default", {
    receipt: { correlation_id: "74c21365", task_id: "T74c2-fe", record_count: 3 },
    records: [
      { record: "1", kind: "task", status: "present" },
      { record: "2", kind: "plan", status: "present" },
      { record: "3", kind: "result", status: "present" },
    ],
  });
  assert.match(html, /1 ultrathink orchestrate request, 1 correlation id: 74c21365/);
  assert.match(html, /3 records for 1 correlation, 0 missing/);
  assert.match(html, /<label for="correlation-id">/);
  assert.match(html, /value="74c21365"/);
  assert.match(html, /value="T74c2-fe"/);
  assert.match(html, /Correlation id and task id are unchanged through handling/);
  assert.match(html, /View records/);
  assert.match(html, /No completion is implied before the result record exists/);
});

test("upgrade quality shows the 22-crate checklist, both languages and the approval record", () => {
  const html = renderScreen("SCR-upgrade-quality", "default", {
    quality: { crates: 22, findings: 0, exit_code: 0 },
    checklist: [
      { label: "22 crates format/lint", done: true },
      { label: "both languages", done: true },
    ],
  });
  assert.match(html, /1 upgrade/);
  assert.match(html, /Quality repeated after upgrade/);
  assert.match(html, /22 crates, 0 findings, exit code 0/);
  assert.match(html, /Both languages: 0 findings total, exit code 0/);
  assert.match(html, /Approval record: 1 upgrade, quality repeated after upgrade/);
  assert.match(html, /Default engine remains python \(0 flips\)/);
  assert.match(html, /View evidence/);
});

// --- Injection and token safety ---

test("esc neutralizes tags, quotes and ampersands", () => {
  assert.equal(esc(`<script>"alert"&'</script>`), "&lt;script&gt;&quot;alert&quot;&amp;&#39;&lt;/script&gt;");
});

test("no dynamic string is interpolated unescaped", () => {
  const html = renderScreen("SCR-capability-inventory", "default", {
    bindings: { principal_total: 1, native_symbols: 1, gaps: 1, agents: 1, uncounted: 0, missing_agents: 0 },
    rows: [{ capability: "<img src=x onerror=alert(1)>", owner: "a", coverage: "bound" }],
    agentRows: [],
  });
  assert.doesNotMatch(html, /<img/);
  assert.match(html, /&lt;img/);
});

test("screens.mjs carries no colour/spacing literals (tokens.css only)", async () => {
  const src = await readFile(new URL("./src/screens.mjs", import.meta.url), "utf8");
  assert.doesNotMatch(src, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(src, /\b\d+px\b/);
});

// --- Catalog and retained 1.1.0 screens ---

const CREATOR_SPEC_STATES = {
  "SCR-creator-request": ["default", "loading", "error.network", "error.validation", "empty.no-requests", "success"],
  "SCR-gap-listing": ["default", "loading", "error.network", "error.validation", "empty.no-gaps", "success"],
  "SCR-capability-register": ["default", "loading", "error.network", "error.validation", "empty.no-capabilities", "success"],
  "SCR-specialist-gate": ["default", "loading", "error.network", "error.validation", "empty.no-domains", "success"],
  "SCR-pattern-catalog": ["default", "loading", "error.network", "error.validation", "empty.no-patterns", "success"],
  "SCR-gsd-tracking": ["default", "loading", "error.network", "error.validation", "empty.no-phases", "success"],
  "SCR-task-graph": ["default", "loading", "error.network", "error.validation", "empty.no-nodes", "success"],
  "SCR-tool-shelf": ["default", "loading", "error.network", "error.validation", "empty.no-tools", "empty.no-proposals", "success"],
  "SCR-governance-gate": ["default", "loading", "error.network", "error.validation", "empty.no-proposals", "success"],
};

test("component catalog lists all twenty-two screens with spec states each", async () => {
  assert.equal(COMPONENT_CATALOG.length, 22);
  for (const entry of COMPONENT_CATALOG) {
    assert.deepEqual(entry.states, CREATOR_SPEC_STATES[entry.id] ?? SPEC_STATES, entry.id);
    const page = await readFile(new URL(`../${entry.page}`, import.meta.url), "utf8");
    assert.match(page, /<html lang="en">/, entry.page);
    assert.match(page, /tokens\.css/, entry.page);
  }
});

test("retained 1.1.0 screens still render (N-1 window)", () => {
  assert.match(
    renderScreen("SCR-bindings-inventory", "default", { inventory: null, rows: [], packs: [], shared: [] }),
    /Bindings inventory/,
  );
  assert.match(
    renderScreen("SCR-worker-pool", "default", { pool: null, order: null }),
    /Worker pool/,
  );
});

// --- Graph node/edge reuse inventory (contracts/graph-reuse.json) ---

test("graph reuse inventory pins task-graph, orchestration-trace and parity-verification node/edge reuse [contracts/graph-reuse.json]", async () => {
  const raw = await readFile(new URL("../contracts/graph-reuse.json", import.meta.url), "utf8");
  const inventory = JSON.parse(raw);
  assert.equal(inventory.title, "GraphReuse");
  assert.deepEqual(
    inventory.screens.map((s) => s.screen_id),
    ["SCR-task-graph", "SCR-orchestration-trace", "SCR-parity-verification"],
  );
  assert.match(inventory.single_writer_core.module, /graph_planner/);
  for (const screen of inventory.screens) {
    assert.ok(screen.node_fields.length > 0, screen.screen_id);
    assert.ok(screen.edge_fields.length > 0, screen.screen_id);
  }
});
