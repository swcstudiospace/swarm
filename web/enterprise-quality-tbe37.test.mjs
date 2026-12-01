// Component tests for Tbe37-fe: API-GsdQualityGate 1.5.0 client binding and
// the five enterprise screens (docs/design/ux-spec-Tbe37-ux.md, correlation
// be3738f5-8417-4e71-8dc4-3316ab4c4cd7, brief byte-identical to T5059).
// Run: node --test web/enterprise-quality-tbe37.test.mjs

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
  "SCR-pattern-catalog",
  "SCR-gsd-tracking",
  "SCR-task-graph",
  "SCR-tool-shelf",
  "SCR-governance-gate",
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

test("getPatternCatalog GETs /patterns/catalog and returns 1 entry 0 violations", async () => {
  const fetchImpl = fakeFetch({ codebase: "agent-swarm", catalog_entries: 1, owners: 1, review_records: 1, high_severity_violations: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.getPatternCatalog();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/patterns/catalog");
  assert.equal(fetchImpl.calls[0].init.method, "GET");
  assert.equal(body.catalog_entries, 1);
  assert.equal(body.high_severity_violations, 0);
});

test("listGsdPhaseMirrors GETs /trackers/gsd-phases and returns 12 issues", async () => {
  const fetchImpl = fakeFetch({ phases_total: 12, linear_issues: 12, notion_pages: 12, duplicate_titles: 0, sub_issues: 12, orphaned_sub_issues: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.listGsdPhaseMirrors();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/trackers/gsd-phases");
  assert.equal(body.linear_issues, 12);
  assert.equal(body.orphaned_sub_issues, 0);
});

test("getGraphStatus GETs /graph/status and returns 10 nodes 12 links 30 workers", async () => {
  const fetchImpl = fakeFetch({ nodes: 10, predecessor_links: 12, start_node: "Tbe37-req", violations: 0, stalled_nodes: 0, stalled_unreported: 0, owners: 30, active_workers: 30, worker_cap: 30, p95_ms: 100 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.getGraphStatus();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/graph/status");
  assert.equal(body.nodes, 10);
  assert.equal(body.worker_cap, 30);
});

test("searchToolShelf GETs /shelf/search with encoded capability", async () => {
  const fetchImpl = fakeFetch({ capability: "graph.engine", catalog_rows: 1, duplicate_rows: 0, reuse_records: 1, duplicate_requests: 0, agents: 30 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.searchToolShelf("graph.engine");
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/shelf/search?capability=graph.engine");
  assert.equal(body.agents, 30);
});

test("listImprovementProposals GETs /creator/proposals and returns 10 proposals", async () => {
  const fetchImpl = fakeFetch({ sessions_checked: 10, proposals: 10, uncounted_gaps: 0, dangling_links: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.listImprovementProposals();
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/proposals");
  assert.equal(body.proposals, 10);
});

test("getPromotionGate GETs /creator/promotions/{id}/gate and returns 1 refusal record", async () => {
  const fetchImpl = fakeFetch({ proposal_id: "prop-1", high_severity_findings: 1, promotions: 0, refusal_records: 1, approval_records: 1, test_records: 1, credential_findings: 0, secret_findings: 0 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1", fetchImpl });
  const body = await client.getPromotionGate("prop-1");
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/creator/promotions/prop-1/gate");
  assert.equal(body.refusal_records, 1);
});

test("missing required response field fails closed with E-CONTRACT", async () => {
  const client = createQualityGateClient({
    baseUrl: "http://x/v1",
    fetchImpl: fakeFetch({ nodes: 10, predecessor_links: 12, start_node: "Tbe37-req", violations: 0 }),
  });
  await assert.rejects(client.getGraphStatus(), (err) => err instanceof ContractError && err.code === "E-CONTRACT");
});

// --- State parity with ux.spec-Tbe37-ux ---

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

test("every new screen renders all spec states without throwing", () => {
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
  assert.match(renderScreen("SCR-pattern-catalog", "empty.no-patterns", {}), /No results yet/);
  assert.match(renderScreen("SCR-gsd-tracking", "empty.no-phases", {}), /No results yet/);
  assert.match(renderScreen("SCR-task-graph", "empty.no-nodes", {}), /No results yet/);
  assert.match(renderScreen("SCR-tool-shelf", "empty.no-tools", {}), /No results yet/);
  assert.match(renderScreen("SCR-tool-shelf", "empty.no-proposals", {}), /No results yet/);
  assert.match(renderScreen("SCR-governance-gate", "empty.no-proposals", {}), /No results yet/);
});

test("unknown screen and unknown state throw (fail closed)", () => {
  assert.throws(() => renderScreen("SCR-nope", "default", {}), /unknown screen/);
  assert.throws(() => renderScreen("SCR-pattern-catalog", "weird", {}), /unknown state/);
  // RF-006: any empty.* outside the spec-exact allowlist fails closed.
  assert.throws(() => renderScreen("SCR-pattern-catalog", "empty.typo", {}), /unknown state/);
  assert.throws(() => renderScreen("SCR-pattern-catalog", "empty.", {}), /unknown state/);
  assert.throws(() => renderScreen("SCR-pattern-catalog", "empty.no-result", {}), /unknown state/);
});

test("headings start at h1 and sections use h2 in focus order", () => {
  const catalog = renderScreen("SCR-pattern-catalog", "default", { catalog: null, rows: [] });
  assert.match(catalog, /^<h1>Pattern catalog<\/h1>/);
  const stripIdx = catalog.indexOf('id="catalog-strip-h"');
  const tableIdx = catalog.indexOf('id="catalog-table-h"');
  const evidenceIdx = catalog.indexOf('id="view-evidence-button-h"');
  assert.ok(stripIdx > -1 && tableIdx > stripIdx && evidenceIdx > tableIdx, "pattern-catalog focus order");
  const shelf = renderScreen("SCR-tool-shelf", "default", { shelf: null, proposals: null, shelfRows: [], proposalRows: [] });
  const searchIdx = shelf.indexOf('id="shelf-search-h"');
  const shelfTableIdx = shelf.indexOf('id="shelf-table-h"');
  const proposalIdx = shelf.indexOf('id="proposal-table-h"');
  const evidenceIdx2 = shelf.indexOf('id="view-evidence-button-h"');
  assert.ok(searchIdx < shelfTableIdx && shelfTableIdx < proposalIdx && proposalIdx < evidenceIdx2, "tool-shelf focus order");
  const gate = renderScreen("SCR-governance-gate", "default", { gate: null, checklist: [] });
  const gateIdx = gate.indexOf('id="gate-checklist-h"');
  const approvalIdx = gate.indexOf('id="approval-record-h"');
  const gateEvidenceIdx = gate.indexOf('id="view-evidence-button-h"');
  assert.ok(gateIdx < approvalIdx && approvalIdx < gateEvidenceIdx, "governance-gate focus order");
});

// --- Per-screen spec content ---

test("pattern catalog shows 1 codebase 1 entry 1 owner 1 review and 0 violations", () => {
  const html = renderScreen("SCR-pattern-catalog", "default", {
    catalog: { codebase: "agent-swarm", catalog_entries: 1, owners: 1, review_records: 1, high_severity_violations: 0 },
    rows: [{ pattern: "capability-shelf", owner: "A06", review_record: "rev-1", violations: 0 }],
  });
  assert.match(html, /1 codebase in scope: agent-swarm/);
  assert.match(html, /1 catalog entries/);
  assert.match(html, /1 owners/);
  assert.match(html, /1 review records/);
  assert.match(html, /Pattern catalog/);
  assert.match(html, /capability-shelf/);
  assert.match(html, /0 high-severity violations across 1 scan/);
  assert.match(html, /Engine: python \(default\)/);
});

test("pattern catalog violation banner shows when violations > 0 without hiding the table", () => {
  const html = renderScreen("SCR-pattern-catalog", "default", {
    catalog: { codebase: "agent-swarm", catalog_entries: 1, owners: 1, review_records: 1, high_severity_violations: 2 },
    rows: [{ pattern: "capability-shelf", owner: "A06", review_record: "rev-1", violations: 2 }],
  });
  assert.match(html, /Violation banner: 2 high-severity violations/);
  assert.match(html, /capability-shelf/);
});

test("gsd tracking shows 12 phases 12 issues 0 duplicate titles and parent links", () => {
  const html = renderScreen("SCR-gsd-tracking", "default", {
    mirrors: { phases_total: 12, linear_issues: 12, notion_pages: 12, duplicate_titles: 0, sub_issues: 12, orphaned_sub_issues: 0 },
    rows: [{ phase: "phase-1", issue: "issue-1", sub_issue: "sub-1", parent: "issue-1", notion: "notion-1" }],
  });
  assert.match(html, /12 phases/);
  assert.match(html, /12 Linear issues/);
  assert.match(html, /0 duplicate titles/);
  assert.match(html, /phase-1/);
  assert.match(html, /19|notion-1/);
  assert.match(html, /Parent links: 12 sub-issues with parent links/);
  assert.match(html, /Orphaned sub-issues: 0/);
});

test("gsd tracking duplicate-title warning shows when duplicates > 0", () => {
  const html = renderScreen("SCR-gsd-tracking", "default", {
    mirrors: { phases_total: 12, linear_issues: 12, notion_pages: 12, duplicate_titles: 1, sub_issues: 12, orphaned_sub_issues: 0 },
    rows: [],
  });
  assert.match(html, /Warning: 1 duplicate titles detected/);
});

test("task graph shows 10 nodes 12 links 1 start 30 workers and stalled owners", () => {
  const html = renderScreen("SCR-task-graph", "default", {
    graph: { nodes: 10, predecessor_links: 12, start_node: "Tbe37-req", violations: 0, stalled_nodes: 1, stalled_unreported: 0, owners: 30, active_workers: 30, worker_cap: 30, p95_ms: 100 },
    nodes: [
      { node: "n-1", owner: "A06", predecessors: 1, ready_position: 1, status: "done" },
      { node: "n-2", owner: "A05", predecessors: 2, ready_position: 2, status: "stalled" },
    ],
  });
  assert.match(html, /10 nodes, 12 predecessor links, start node: Tbe37-req, 0 violations/);
  assert.match(html, /n-2/);
  assert.match(html, /owner A05/);
  assert.match(html, /30 active of cap 30/);
  assert.match(html, /stalled unreported: 0/);
  assert.match(html, /Show stalled only/);
});

test("tool shelf shows 30 agents 1 shelf 1 row and 10 proposals 0 dangling", () => {
  const html = renderScreen("SCR-tool-shelf", "default", {
    shelf: { capability: "graph.engine", catalog_rows: 1, duplicate_rows: 0, reuse_records: 1, duplicate_requests: 0, agents: 30 },
    proposals: { sessions_checked: 10, proposals: 10, uncounted_gaps: 0, dangling_links: 0 },
    shelfRows: [{ capability: "graph.engine", tool: "shelf-tool-1", reuse: "1 recorded", duplicates: 0 }],
    proposalRows: [{ proposal: "prop-1", session: "sess-1", link: "sess-1", status: "open" }],
  });
  assert.match(html, /30 agents, 1 shared shelf/);
  assert.match(html, /Shelf search/);
  assert.match(html, /graph.engine/);
  assert.match(html, /10 sessions, 10 proposals/);
  assert.match(html, /dangling links: 0/);
  assert.match(html, /href="#session-sess-1"/);
  assert.match(html, /Uncounted gaps: 0/);
});

test("governance gate refuses promotion on 1 high-severity finding and records approval when clear", () => {
  const refused = renderScreen("SCR-governance-gate", "default", {
    gate: { proposal_id: "prop-1", high_severity_findings: 1, promotions: 0, refusal_records: 1, approval_records: 1, test_records: 1, credential_findings: 0, secret_findings: 0 },
    checklist: [{ label: "high-severity findings checked", done: true }],
  });
  assert.match(refused, /Promotion REFUSED/);
  assert.match(refused, /1 high-severity findings/);
  assert.match(refused, /Refusal records: 1/);
  assert.match(refused, /Approval record: 1; test records: 1/);
  assert.match(refused, /Secret values are redacted/);
  const allowed = renderScreen("SCR-governance-gate", "default", {
    gate: { proposal_id: "prop-2", high_severity_findings: 0, promotions: 1, refusal_records: 0, approval_records: 1, test_records: 1, credential_findings: 0, secret_findings: 0 },
    checklist: [{ label: "high-severity findings checked", done: true }],
  });
  assert.match(allowed, /Promotion allowed/);
  assert.match(allowed, /0 high-severity findings/);
});

// --- Injection and token safety ---

test("esc neutralizes tags, quotes and ampersands", () => {
  assert.equal(esc(`<script>"alert"&'</script>`), "&lt;script&gt;&quot;alert&quot;&amp;&#39;&lt;/script&gt;");
});

test("no dynamic string is interpolated unescaped", () => {
  const html = renderScreen("SCR-pattern-catalog", "default", {
    catalog: { codebase: "<img src=x onerror=alert(1)>", catalog_entries: 1, owners: 1, review_records: 1, high_severity_violations: 0 },
    rows: [{ pattern: "<script>alert(1)</script>", owner: "A06", review_record: "rev-1", violations: 0 }],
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

// --- Catalog and retained 1.4.0 screens ---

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

test("retained 1.4.0 screens still render (N-1 window)", () => {
  assert.match(
    renderScreen("SCR-specialist-gate", "default", { specialist: null, gate: null, checklist: [] }),
    /Specialist gate/,
  );
  assert.match(
    renderScreen("SCR-upgrade-quality", "default", { quality: null, checklist: [] }),
    /Upgrade quality/,
  );
});

// --- n3 quality bar hardening (SPE-41934): boundary inputs, structured
// fail-closed errors, state/a11y/disabled coverage, secure defaults. Uses only
// the existing harness imports above; no new product surface.

test("n3 client rejects null/empty baseUrl with structured E-CONTRACT", () => {
  for (const baseUrl of ["", null, undefined]) {
    assert.throws(
      () => createQualityGateClient({ baseUrl, fetchImpl: fakeFetch({}) }),
      (err) => err instanceof ContractError && err.code === "E-CONTRACT" && err.name === "ContractError",
      `baseUrl ${String(baseUrl)} must fail closed`,
    );
  }
});

test("n3 client fails closed with structured error on HTTP 500", async () => {
  const client = createQualityGateClient({
    baseUrl: "http://x/v1",
    fetchImpl: fakeFetch({}, 500),
  });
  await assert.rejects(
    client.getGraphStatus(),
    (err) => err instanceof ContractError && err.code === "E-CONTRACT" && /HTTP 500/.test(err.message),
  );
});

test("n3 client surfaces abort/timeout instead of silent default data", async () => {
  const client = createQualityGateClient({
    baseUrl: "http://x/v1",
    fetchImpl: async () => {
      const err = new Error("aborted");
      err.name = "AbortError";
      throw err;
    },
  });
  await assert.rejects(client.getGraphStatus(), (err) => err instanceof Error && err.name === "AbortError");
});

test("n3 client encodes unsafe input and pins same-origin credentials", async () => {
  const fetchImpl = fakeFetch({ capability: "a&b", catalog_rows: 1, duplicate_rows: 0, reuse_records: 1, duplicate_requests: 0, agents: 30 });
  const client = createQualityGateClient({ baseUrl: "http://x/v1/", fetchImpl });
  await client.searchToolShelf("a&b=c/d?");
  assert.equal(fetchImpl.calls[0].url, "http://x/v1/shelf/search?capability=a%26b%3Dc%2Fd%3F");
  assert.equal(fetchImpl.calls[0].init.credentials, "same-origin", "cross-origin default must stay pinned");
  assert.equal(fetchImpl.calls[0].init.method, "GET");
});

test("n3 null/empty/whitespace screen and state inputs fail closed", () => {
  assert.throws(() => renderScreen(null, "default", {}), /unknown screen/);
  assert.throws(() => renderScreen("SCR-pattern-catalog", null, {}), /unknown state/);
  assert.throws(() => renderScreen("SCR-pattern-catalog", "", {}), /unknown state/);
  assert.throws(() => renderScreen("SCR-pattern-catalog", "  default  ", {}), /unknown state/);
  assert.equal(esc(null), "", "esc must coerce null to empty");
  assert.equal(esc(undefined), "", "esc must coerce undefined to empty");
});

test("n3 loading/error/success/disabled states carry a11y roles, retry target and labels", () => {
  const loading = renderScreen("SCR-pattern-catalog", "loading", {});
  assert.match(loading, /role="status"/, "loading needs a live region");
  assert.match(loading, /aria-hidden="true"/, "loading skeleton must be hidden from AT");
  const net = renderScreen("SCR-pattern-catalog", "error.network", {});
  assert.match(net, /role="alert"/, "network error needs an alert");
  assert.match(net, /<button type="button" data-action="retry">/, "network error needs a retry target");
  assert.doesNotMatch(net, /on(click|submit|error)=/i, "no inline handlers (CSP)");
  assert.match(renderScreen("SCR-pattern-catalog", "error.validation", {}), /role="alert"/);
  assert.match(renderScreen("SCR-pattern-catalog", "success", {}), /role="status">All green/);
  const gated = renderScreen("SCR-release", "default", { engine: null, checklist: [{ label: "evidence", done: true }], ci: null });
  assert.match(gated, /data-action="merge" disabled/, "merge stays disabled until CI is green");
  assert.match(gated, /aria-label="evidence"/, "checklist keeps its accessible name");
  assert.match(gated, /<label for="check-evidence">/, "checklist keeps its label association");
  const green = renderScreen("SCR-release", "default", { engine: null, checklist: [], ci: { pr_number: 1, all_green: true } });
  assert.match(green, /data-action="merge" >Merge to main/, "merge enables on all-green CI");
});
