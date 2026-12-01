// Component tests for T6dc4-fe: API-GsdQualityGate 1.4.0 client binding and
// the four self-improving creator screens (docs/design/ux-spec-t6dc4.md).
// Run: node --test web/tool-creator-t6dc4.test.mjs
// OMP reuse (SPE-41935, q2 scaffold template): this file also carries one
// runnable scaffold example, test "omp-reuse scaffold example (SPE-41935)"
// at the end, mirroring docs/design/omp-reuse-SPE41935.md §1 (C1 template:
// CONTEXT/PLAN/SUMMARY + STATE/ROADMAP checklist). Dependency-free inline
// example only; no web/src/*, omp/src/*, or omp/test/* changes.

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

const LEGACY_STATES = ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"];
const NEW_SCREENS = [
  "SCR-creator-request",
  "SCR-gap-listing",
  "SCR-capability-register",
  "SCR-specialist-gate",
];
const SPEC_STATES_BY_SCREEN = {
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

test("submitCreatorRequest POSTs to /creator/requests and returns 202 body", async () => {
  const fetchImpl = fakeFetch({ request_id: "req-1", agent_id: "A06", creator_entries: 30, verdict_records: 1, lost_requests: 0 }, 202);
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.submitCreatorRequest({ agent_id: "A06", capability: "missing" });
  assert.equal(fetchImpl.calls.length, 1);
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/requests");
  assert.equal(fetchImpl.calls[0].init.method, "POST");
  assert.equal(fetchImpl.calls[0].init.headers["content-type"], "application/json");
  assert.equal(body.creator_entries, 30);
  assert.equal(body.lost_requests, 0);
});

test("listCreatorGaps GETs /creator/gaps and returns 10 gap records", async () => {
  const fetchImpl = fakeFetch({ sessions_checked: 10, gap_records: 10, uncounted_gaps: 0, dangling_links: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.listCreatorGaps();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/gaps");
  assert.equal(fetchImpl.calls[0].init.method, "GET");
  assert.equal(body.gap_records, 10);
  assert.equal(body.dangling_links, 0);
});

test("registerCapability POSTs to /creator/capabilities", async () => {
  const fetchImpl = fakeFetch({ capability_id: "cap-1", owner: "A06", test_records: 1, missing_owners: 0, duplicate_rows: 0 }, 202);
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.registerCapability({ capability_id: "cap-1", owner: "A06" });
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/capabilities");
  assert.equal(fetchImpl.calls[0].init.method, "POST");
  assert.equal(body.test_records, 1);
});

test("reviseCapability POSTs to /creator/capabilities/{id}/revise with payload body", async () => {
  const fetchImpl = fakeFetch({ capability_id: "cap-1", regressions: 0, improvement_records: 1, divergence_cases: 0, paired_runs: 1, wall_clock_parity: true }, 202);
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.reviseCapability("cap-1", { pattern: "session-pattern" });
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/capabilities/cap-1/revise");
  assert.equal(fetchImpl.calls[0].init.method, "POST");
  assert.equal(fetchImpl.calls[0].init.body, JSON.stringify({ pattern: "session-pattern" }));
  assert.equal(body.divergence_cases, 0);
});

test("createSpecialist POSTs to /creator/specialists", async () => {
  const fetchImpl = fakeFetch({ agent_id: "A31", domain: "tooling", capability_set: 10, owner_records: 1, active_workers: 30, worker_cap: 30, spawns_beyond_cap: 0 }, 202);
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.createSpecialist({ domain: "tooling" });
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/specialists");
  assert.equal(body.active_workers, 30);
  assert.equal(body.spawns_beyond_cap, 0);
});

test("getCreatorGate GETs /creator/runs/{id}/gate", async () => {
  const fetchImpl = fakeFetch({ run_id: "run-1", high_severity_findings: 1, promotions: 0, refusal_records: 1, credential_findings: 0, secret_findings: 0, high_severity_violations: 0, exit_code: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.getCreatorGate("run-1");
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/runs/run-1/gate");
  assert.equal(fetchImpl.calls[0].init.method, "GET");
  assert.equal(body.refusal_records, 1);
  assert.equal(body.promotions, 0);
});

test("tracker-mirror operations are bound for the 1.4.0 contract (1.3.0 surface)", async () => {
  const fetchImpl = fakeFetch({ phases_total: 12, linear_issues: 12, notion_pages: 12, duplicate_titles: 0, missing_links: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.listTrackerMirrors();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/trackers/mirrors");
  assert.equal(body.phases_total, 12);
});

test("recomputeReadyOrder POSTs to /trackers/ready-order/recompute", async () => {
  const fetchImpl = fakeFetch({ nodes: 8, predecessor_links: 7, start_node: "n1", violations: 0, divergence_cases: 0, paired_runs: 1, wall_clock_parity: true, active_workers: 29, worker_cap: 30, stalled_tasks: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.recomputeReadyOrder({ completion: 1 });
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/trackers/ready-order/recompute");
  assert.equal(fetchImpl.calls[0].init.method, "POST");
  assert.equal(body.nodes, 8);
});

test("missing required response field fails closed with E-CONTRACT", async () => {
  const client = createQualityGateClient({
    baseUrl: "http://x/v1",
    fetchImpl: fakeFetch({ sessions_checked: 10, gap_records: 10, uncounted_gaps: 0 }),
  });
  await assert.rejects(client.listCreatorGaps(), (err) => err instanceof ContractError && err.code === "E-CONTRACT");
});

// --- State parity with ux.spec ---

test("legacy STATES retained; new screens use spec-exact empty states", () => {
  assert.deepEqual(STATES, LEGACY_STATES);
  for (const id of NEW_SCREENS) {
    assert.ok(SCREENS.includes(id), id);
    const entry = COMPONENT_CATALOG.find((c) => c.id === id);
    assert.ok(entry, id);
    assert.deepEqual(entry.states, SPEC_STATES_BY_SCREEN[id], id);
  }
  assert.equal(SCREENS.length, 22);
});

test("every new screen renders all six states without throwing", () => {
  for (const id of NEW_SCREENS) {
    for (const state of SPEC_STATES_BY_SCREEN[id]) {
      const html = renderScreen(id, state, {});
      assert.equal(typeof html, "string", `${id} ${state}`);
      assert.match(html, /<h1>/, `${id} ${state}`);
    }
  }
});

test("state blocks render for loading, both errors, empty and success on new screens", () => {
  for (const id of NEW_SCREENS) {
    assert.match(renderScreen(id, "loading", {}), /Loading/, id);
    assert.match(renderScreen(id, "error.network", {}), /Network error/, id);
    assert.match(renderScreen(id, "error.validation", {}), /Validation error/, id);
    assert.match(renderScreen(id, "success", {}), /All green/, id);
  }
  assert.match(renderScreen("SCR-creator-request", "empty.no-requests", {}), /No results yet/);
  assert.match(renderScreen("SCR-gap-listing", "empty.no-gaps", {}), /No results yet/);
  assert.match(renderScreen("SCR-capability-register", "empty.no-capabilities", {}), /No results yet/);
  assert.match(renderScreen("SCR-specialist-gate", "empty.no-domains", {}), /No results yet/);
});

test("unknown screen and unknown state throw (fail closed)", () => {
  assert.throws(() => renderScreen("SCR-nope", "default", {}), /unknown screen/);
  assert.throws(() => renderScreen("SCR-creator-request", "weird", {}), /unknown state/);
});

test("headings start at h1 and sections use h2 in focus order", () => {
  const html = renderScreen("SCR-creator-request", "default", { request: null, agentRows: [] });
  assert.match(html, /^<h1>Creator request<\/h1>/);
  const stripIdx = html.indexOf('id="request-strip-h"');
  const tableIdx = html.indexOf('id="reachability-table-h"');
  const evidenceIdx = html.indexOf('id="evidence-button-h"');
  assert.ok(stripIdx > -1 && tableIdx > stripIdx && evidenceIdx > tableIdx, "creator-request focus order");
  const specialist = renderScreen("SCR-specialist-gate", "default", { specialist: null, gate: null, checklist: [] });
  const summaryIdx = specialist.indexOf('id="specialist-summary-h"');
  const capacityIdx = specialist.indexOf('id="capacity-strip-h"');
  const gateIdx = specialist.indexOf('id="gate-checklist-h"');
  const approvalIdx = specialist.indexOf('id="approval-record-h"');
  const evidenceIdx2 = specialist.indexOf('id="view-evidence-button-h"');
  assert.ok(summaryIdx < capacityIdx && capacityIdx < gateIdx && gateIdx < approvalIdx && approvalIdx < evidenceIdx2, "specialist-gate focus order");
});

// --- Per-screen spec content ---

test("creator request shows 1 of 30, verdict records, reachability table and python default", () => {
  const html = renderScreen("SCR-creator-request", "default", {
    request: { request_id: "req-1", agent_id: "A06", creator_entries: 30, verdict_records: 1, lost_requests: 0 },
    agentRows: [
      { agent: "A01", entry: "1 each", verdict: "1 recorded" },
      { agent: "A06", entry: "1 each", verdict: "1 recorded" },
    ],
  });
  assert.match(html, /1 request from 1 of 30 agents/);
  assert.match(html, /1 verdict records/);
  assert.match(html, /0 lost requests/);
  assert.match(html, /30 creator entries/);
  assert.match(html, /Engine: python \(default\)/);
  assert.match(html, /Creator reachability/);
  assert.match(html, /A01/);
  assert.match(html, /Lost requests: 0/);
  assert.match(html, /data-variant="ghost"/);
});

test("gap listing shows 10 sessions, 10 gap records and session links", () => {
  const html = renderScreen("SCR-gap-listing", "default", {
    gaps: { sessions_checked: 10, gap_records: 10, uncounted_gaps: 0, dangling_links: 0 },
    rows: [{ session: "sess-1", gap: "gap-1", link: "sess-1" }],
  });
  assert.match(html, /10 sessions/);
  assert.match(html, /10 gap records/);
  assert.match(html, /0 uncounted gaps/);
  assert.match(html, /Gap records/);
  assert.match(html, /sess-1/);
  assert.match(html, /href="#session-sess-1"/);
  assert.match(html, /Uncounted gaps: 0/);
  assert.match(html, /Engine: python \(default\)/);
});

test("capability register shows owner, test record, revision and parity", () => {
  const html = renderScreen("SCR-capability-register", "default", {
    register: { capability_id: "cap-1", owner: "A06", test_records: 1, missing_owners: 0, duplicate_rows: 0 },
    revision: { capability_id: "cap-1", regressions: 0, improvement_records: 1, divergence_cases: 0, paired_runs: 1, wall_clock_parity: true },
    rows: [{ capability: "cap-1", owner: "A06", row: "1", improvement: "1 recorded" }],
  });
  assert.match(html, /1 new capability/);
  assert.match(html, /1 owner/);
  assert.match(html, /Capability register/);
  assert.match(html, /0 regressions, 1 improvement records/);
  assert.match(html, /0 divergences across 1 runs/);
  assert.match(html, /Approval record/);
  assert.match(html, /Engine: python \(default\)/);
});

test("specialist gate shows capacity 30, refusal record and merge-path violations", () => {
  const html = renderScreen("SCR-specialist-gate", "default", {
    specialist: { agent_id: "A31", domain: "tooling", capability_set: 10, owner_records: 1, active_workers: 30, worker_cap: 30, spawns_beyond_cap: 0 },
    gate: { run_id: "run-1", high_severity_findings: 1, promotions: 0, refusal_records: 1, credential_findings: 0, secret_findings: 0, high_severity_violations: 0, exit_code: 0 },
    checklist: [{ label: "high-severity findings checked", done: true }],
  });
  assert.match(html, /1 new agent/);
  assert.match(html, /A31/);
  assert.match(html, /tooling/);
  assert.match(html, /30 active of cap 30/);
  assert.match(html, /0 spawns beyond cap/);
  assert.match(html, /1 high-severity findings/);
  assert.match(html, /Refusal records: 1/);
  assert.match(html, /promotions while blocked: 0/);
  assert.match(html, /High-severity violations on merge path: 0/);
  assert.match(html, /Engine: python \(default\)/);
});

// --- Injection and token safety ---

test("esc neutralizes tags, quotes and ampersands", () => {
  assert.equal(esc(`<script>"alert"&'</script>`), "&lt;script&gt;&quot;alert&quot;&amp;&#39;&lt;/script&gt;");
});

test("no dynamic string is interpolated unescaped", () => {
  const html = renderScreen("SCR-creator-request", "default", {
    request: { request_id: "<img src=x onerror=alert(1)>", agent_id: "A06", creator_entries: 30, verdict_records: 1, lost_requests: 0 },
    agentRows: [{ agent: "<script>alert(1)</script>", entry: "1 each", verdict: "1 recorded" }],
  });
  assert.doesNotMatch(html, /<img/);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;img/);
  assert.match(html, /&lt;script&gt;/);
});

test("screens.mjs carries no colour/spacing literals (tokens.css only)", async () => {
  const src = await readFile(new URL("./src/screens.mjs", import.meta.url), "utf8");
  assert.doesNotMatch(src, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(src, /\b\d+px\b/);
});

// --- Catalog and retained 1.2.0 screens ---

test("component catalog lists all twenty-two screens with spec states and pages", async () => {
  assert.equal(COMPONENT_CATALOG.length, 22);
  for (const entry of COMPONENT_CATALOG) {
    const expected = SPEC_STATES_BY_SCREEN[entry.id] ?? LEGACY_STATES;
    assert.deepEqual(entry.states, expected, entry.id);
    const page = await readFile(new URL(`../${entry.page}`, import.meta.url), "utf8");
    assert.match(page, /<html lang="en">/, entry.page);
    assert.match(page, /tokens\.css/, entry.page);
  }
});

test("retained 1.2.0 screens still render (N-1 window)", () => {
  assert.match(
    renderScreen("SCR-graph-decomposition", "default", { validation: null, subtasks: [], readyOrder: null }),
    /Graph decomposition/,
  );
  assert.match(
    renderScreen("SCR-upgrade-quality", "default", { quality: null, checklist: [] }),
    /Upgrade quality/,
  );
});
// --- OMP reuse scaffold example (SPE-41935, C1 template) ---
//
// Runnable example of docs/design/omp-reuse-SPE41935.md §1: a phase
// scaffold with CONTEXT/PLAN/SUMMARY sections plus the STATE/ROADMAP
// checklist. Inline and dependency-free on purpose (no web/src/*,
// omp/src/*, or omp/test/* changes); real scaffolding reuses this shape.

function renderPhaseScaffold({ phase, goal, graphId }) {
  if (!phase || !goal || !graphId) throw new Error("E-CONTRACT: phase, goal and graphId are required");
  return [
    `# Phase ${phase} — ${goal}`,
    "",
    "## CONTEXT",
    `- Graph ID: ${graphId} (immutable once set)`,
    `- Upstream: <satisfied task ids / rows>`,
    `- Inputs: <files, tracker rows, decisions>`,
    "",
    "## PLAN",
    "1. <step> → <owner agent> → <artifact>",
    "2. <step> → <owner agent> → <artifact>",
    "",
    "## STATE / ROADMAP checklist",
    "- [ ] STATE row matches tracker status (STATE > tracker on dispute)",
    "- [ ] ROADMAP phase marked with matching status",
    "- [ ] Graph ID set on every created row, never edited afterwards",
    "- [ ] Re-run is a no-op (duplicate-suppressed) on byte-identical fields",
    "",
    "## SUMMARY",
    "- Completed: <facts>",
    "- Remaining: <next steps>",
    "- Decisions: <decision + rationale>",
    "- Open questions: <unresolved>",
    "",
  ].join("\n");
}

test("omp-reuse scaffold example (SPE-41935): C1 template renders CONTEXT/PLAN/SUMMARY + checklist", () => {
  const input = { phase: 14.7, goal: "OMP plugin and local MCP integration", graphId: "ut-229f932c92" };
  const doc = renderPhaseScaffold(input);
  assert.match(doc, /# Phase 14\.7 — OMP plugin/);
  assert.match(doc, /## CONTEXT/);
  assert.match(doc, /## PLAN/);
  assert.match(doc, /## STATE \/ ROADMAP checklist/);
  assert.match(doc, /## SUMMARY/);
  assert.match(doc, /Graph ID: ut-229f932c92/);
  assert.equal((doc.match(/- \[ \]/g) ?? []).length, 4);
  // Idempotent re-run: byte-identical input re-renders byte-identical output.
  assert.equal(renderPhaseScaffold({ ...input }), doc);
  assert.throws(() => renderPhaseScaffold({ phase: 1, goal: "", graphId: "g" }), /E-CONTRACT/);
});
