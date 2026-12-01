// Component tests for T2484-fe: API-GsdQualityGate 1.1.0 client binding and
// the five Graph Engineering screens (docs/design/ux-spec-t2484.md).
// Run: node --test web/graph-engineering.test.mjs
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
  "SCR-bindings-inventory",
  "SCR-engine-parity",
  "SCR-worker-pool",
  "SCR-omp-dispatch",
  "SCR-release-evidence",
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

test("getGraphInventory GETs /graph/inventory and returns the validated body", async () => {
  const fetchImpl = fakeFetch({ principal_total: 394, native_symbols: 18, gaps: 376, shared_total: 25 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.getGraphInventory();
  assert.equal(fetchImpl.calls.length, 1);
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/graph/inventory");
  assert.equal(fetchImpl.calls[0].init.method, "GET");
  assert.equal(body.gaps, 376);
});

test("missing required response field fails closed with E-CONTRACT", async () => {
  const client = createQualityGateClient({
    baseUrl: "http://x/v1",
    fetchImpl: fakeFetch({ principal_total: 394, native_symbols: 18, shared_total: 25 }),
  });
  await assert.rejects(client.getGraphInventory(), (err) => err instanceof ContractError && err.code === "E-CONTRACT");
});

test("submitDispatch POSTs JSON and enforces required fields", async () => {
  const fetchImpl = fakeFetch({ task_id: "T-1", accepted: true });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  await client.submitDispatch({ task_id: "T-1" });
  const call = fetchImpl.calls[0];
  assert.equal(call.url, "http://x/v1/graph/dispatch");
  assert.equal(call.init.method, "POST");
  assert.equal(call.init.headers["content-type"], "application/json");
  assert.equal(call.init.body, JSON.stringify({ task_id: "T-1" }));
});

test("path parameters are percent-encoded", async () => {
  const fetchImpl = fakeFetch({ task_id: "a/b c", accepted: true });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  await client.waitDispatch("a/b c");
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/graph/dispatch/a%2Fb%20c");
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
  assert.match(renderScreen("SCR-worker-pool", "loading", {}), /Loading/);
  assert.match(renderScreen("SCR-worker-pool", "error.network", {}), /Network error/);
  assert.match(renderScreen("SCR-worker-pool", "error.validation", {}), /Validation error/);
  assert.match(renderScreen("SCR-worker-pool", "empty.no-results", {}), /No results yet/);
  assert.match(renderScreen("SCR-worker-pool", "success", {}), /All green/);
});

test("unknown screen and unknown state throw (fail closed)", () => {
  assert.throws(() => renderScreen("SCR-nope", "default", {}), /unknown screen/);
  assert.throws(() => renderScreen("SCR-worker-pool", "weird", {}), /unknown state/);
});

// --- Per-screen spec content ---

test("bindings inventory shows the 394/18/376 summary and parity runs", () => {
  const html = renderScreen("SCR-bindings-inventory", "default", {
    inventory: { principal_total: 394, native_symbols: 18, gaps: 376, shared_total: 25 },
    rows: [{ capability: "sched_order_ready", owner: "A06", coverage: "native", verdict: "pass" }],
    packs: [{ pack_id: "pack-a", divergence_cases: 0 }],
    shared: [{ pack_id: "shared-a", divergence_cases: 0 }],
  });
  assert.match(html, /394 principal entries/);
  assert.match(html, /18 native symbols/);
  assert.match(html, /376 gaps/);
  assert.match(html, /Engine: python \(default\)/);
  assert.match(html, /sched_order_ready/);
  assert.match(html, /Shared entries: 1 of 25/);
  assert.match(html, /View evidence/);
});

test("engine parity shows codes, retry, claims and fallback; secrets stay redacted", () => {
  const canary = "CANARY-SECRET-SPAN-VALUE";
  const html = renderScreen("SCR-engine-parity", "default", {
    wire: { codes: ["E-CAPACITY", "E-INPUT"], retry_median_divergence_ms: 0 },
    claims: { grants: 1, partial_grants: 0, refusals: 1 },
    fallbackWarnings: ["stale extension build"],
    secretSpan: canary, // unknown prop: the renderer must ignore it (AC-21, NFR-S2)
  });
  assert.match(html, /2 shared error codes/);
  assert.match(html, /median delay difference: 0 ms/);
  assert.match(html, /0 leaks/);
  assert.match(html, /1 grant, 0 partial grants, 1 refusal/);
  assert.match(html, /python fallback active/);
  assert.match(html, /redacted/);
  assert.doesNotMatch(html, /CANARY/);
});

test("worker pool meter carries the cap and the refusal banner", () => {
  const html = renderScreen("SCR-worker-pool", "default", {
    pool: { workers: 30, cap: 30, ceiling: 32 },
    order: { nodes: ["start", "last"], edges: 12, violations: 0 },
  });
  assert.match(html, /aria-valuenow="30"/);
  assert.match(html, /aria-valuemax="30"/);
  assert.match(html, /E-CAPACITY/);
  assert.match(html, /Diamond graph: 2 nodes, 12 edges/);
});

test("omp dispatch restricts runtimes, labels controls and shows the receipt", () => {
  const html = renderScreen("SCR-omp-dispatch", "default", {
    envelope: { correlation_id: "24844b3d", task_id: "T2484-fe" },
    dispatch: { task_id: "T2484-fe", accepted: true, completed: true },
  });
  assert.match(html, /<label for="runtime-select">/);
  assert.match(html, /<option value="claude">claude<\/option>/);
  assert.match(html, /<option value="grok">grok<\/option>/);
  assert.match(html, /<option value="omp">omp<\/option>/);
  assert.match(html, /<label for="correlation-id">/);
  assert.match(html, /value="24844b3d"/);
  assert.match(html, /completions at return: 0/);
  assert.match(html, /Completion: 1 record, exit code 0\./);
});

test("release evidence binds engine selector, stubs, import and promotion", () => {
  const html = renderScreen("SCR-release-evidence", "default", {
    selector: { engine: "python", pure_python: true, rollback_steps: 1 },
    checklist: [{ label: "format/lint/types", done: true }],
    stubs: { matched: 18, missing: 0 },
    importProof: { loaded: true, import_errors: 0 },
    promotion: { signed_records: 1, unsigned_merges: 0 },
  });
  assert.match(html, /Pure-python fallback: on/);
  assert.match(html, /Stubs: 18\/18 entries match/);
  assert.match(html, /SWARM_PURE_PYTHON=1/);
  assert.match(html, /1 signed envelope record/);
  assert.match(html, /resolves in 1 step/);
  assert.match(html, /Promote/);
});

// --- Injection and token safety ---

test("esc neutralizes tags, quotes and ampersands", () => {
  assert.equal(esc(`<script>"alert"&'</script>`), "&lt;script&gt;&quot;alert&quot;&amp;&#39;&lt;/script&gt;");
});

test("no dynamic string is interpolated unescaped", () => {
  const html = renderScreen("SCR-bindings-inventory", "default", {
    inventory: { principal_total: 1, native_symbols: 1, gaps: 1, shared_total: 1 },
    rows: [{ capability: "<img src=x onerror=alert(1)>", owner: "a", coverage: "native", verdict: "pass" }],
    packs: [],
    shared: [],
  });
  assert.doesNotMatch(html, /<img/);
  assert.match(html, /&lt;img/);
});

test("screens.mjs carries no colour/spacing literals (tokens.css only)", async () => {
  const src = await readFile(new URL("./src/screens.mjs", import.meta.url), "utf8");
  assert.doesNotMatch(src, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(src, /\b\d+px\b/);
});

// --- Catalog and retained 1.0.0 screens ---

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

test("retained 1.0.0 screens still render (N-1 window)", () => {
  assert.match(
    renderScreen("SCR-quality-gate", "default", { gates: [], parity: [], sweep: [], ci: null }),
    /Quality gate/,
  );
  assert.match(renderScreen("SCR-release", "default", { engine: null, checklist: [], ci: null }), /Release/);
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
