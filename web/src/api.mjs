// Typed client for API-GsdQualityGate 1.5.0 (contracts/gsd-quality-gate.yaml).
// Every method maps 1:1 to a contract operationId: getQualityGate,
// getParityStatus, getSweepStatus, getWipInventory, getCiVerdict,
// getEngineDefault (1.0.0, retained for the 30-day N-1 window) plus
// getGraphInventory, getWireCodes, submitDispatch, waitDispatch,
// getPackParity, getEngineSelector (1.1.0 Graph Engineering surface) plus
// validateGraph, computeReadyOrder, getBindings, getParityCoverage,
// submitOrchestrate, getQualityCrates (1.2.0 graph-engine specialization) plus
// listTrackerMirrors, getParentLinks, getLockManifestStatus,
// getPatternGateVerdict, getSchedulerReady, recomputeReadyOrder (1.3.0
// tracker-mirror surface) plus submitCreatorRequest, listCreatorGaps,
// registerCapability, reviseCapability, createSpecialist, getCreatorGate
// (1.4.0 self-improving creator surface) plus getPatternCatalog,
// listGsdPhaseMirrors, getGraphStatus, searchToolShelf,
// listImprovementProposals, getPromotionGate (1.5.0 enterprise surface).
// Response shape validation fails closed (E-CONTRACT).

const OPS = {
  getQualityGate: { method: "GET", path: (id) => `/quality/gates/${encodeURIComponent(id)}`, required: ["gate_id", "status", "high_severity_findings"] },
  getParityStatus: { method: "GET", path: (id) => `/quality/parity/${encodeURIComponent(id)}`, required: ["module", "oracle", "divergence_cases"] },
  getSweepStatus: { method: "GET", path: (id) => `/quality/sweep/${encodeURIComponent(id)}`, required: ["sweep_id", "paths_with_verdicts", "paths_total"] },
  getWipInventory: { method: "GET", path: () => "/quality/wip/inventory", required: ["files"] },
  getCiVerdict: { method: "GET", path: (id) => `/quality/ci/${encodeURIComponent(id)}`, required: ["pr_number", "all_green"] },
  getEngineDefault: { method: "GET", path: () => "/quality/engine", required: ["engine"] },
  getGraphInventory: { method: "GET", path: () => "/graph/inventory", required: ["principal_total", "native_symbols", "gaps", "shared_total"] },
  getWireCodes: { method: "GET", path: () => "/graph/codes", required: ["codes", "retry_median_divergence_ms"] },
  submitDispatch: { method: "POST", path: () => "/graph/dispatch", required: ["task_id", "accepted"] },
  waitDispatch: { method: "GET", path: (id) => `/graph/dispatch/${encodeURIComponent(id)}`, required: ["task_id", "accepted"] },
  getPackParity: { method: "GET", path: (id) => `/graph/packs/${encodeURIComponent(id)}/parity`, required: ["pack_id", "divergence_cases"] },
  getEngineSelector: { method: "GET", path: () => "/graph/engine/selector", required: ["engine", "pure_python", "rollback_steps"] },
  validateGraph: { method: "GET", path: () => "/graph/validation", required: ["subtasks", "predecessor_links", "cycles", "dangling_links"] },
  computeReadyOrder: { method: "POST", path: () => "/graph/order", required: ["nodes", "start_node", "violations"] },
  getBindings: { method: "GET", path: () => "/graph/bindings", required: ["principal_total", "native_symbols", "gaps", "agents", "uncounted", "missing_agents"] },
  getParityCoverage: { method: "GET", path: () => "/graph/parity/coverage", required: ["entries", "divergence_cases", "retry_samples", "retry_median_divergence_ms", "secret_leaks"] },
  submitOrchestrate: { method: "POST", path: () => "/graph/orchestrate", required: ["correlation_id", "task_id", "record_count"] },
  getQualityCrates: { method: "GET", path: () => "/graph/quality/crates", required: ["crates", "findings", "exit_code"] },
  listTrackerMirrors: { method: "GET", path: () => "/trackers/mirrors", required: ["phases_total", "linear_issues", "notion_pages", "duplicate_titles", "missing_links"] },
  getParentLinks: { method: "GET", path: () => "/trackers/parent-links", required: ["sub_issues", "parent_links", "orphaned", "reversed_links"] },
  getLockManifestStatus: { method: "GET", path: () => "/trackers/locks", required: ["lock_drift_findings", "high_severity_findings", "deny_verdicts_recorded"] },
  getPatternGateVerdict: { method: "GET", path: () => "/trackers/pattern-gate", required: ["high_severity_violations", "exit_code", "promotion_refused_while_violations"] },
  getSchedulerReady: { method: "GET", path: () => "/trackers/scheduler-ready", required: ["ready_tasks", "stalled_tasks", "idle_slots", "tasks_lost"] },
  recomputeReadyOrder: { method: "POST", path: () => "/trackers/ready-order/recompute", required: ["nodes", "predecessor_links", "start_node", "violations", "divergence_cases", "paired_runs", "wall_clock_parity", "active_workers", "worker_cap", "stalled_tasks"] },
  submitCreatorRequest: { method: "POST", path: () => "/creator/requests", required: ["request_id", "agent_id", "creator_entries", "verdict_records", "lost_requests"] },
  listCreatorGaps: { method: "GET", path: () => "/creator/gaps", required: ["sessions_checked", "gap_records", "uncounted_gaps", "dangling_links"] },
  registerCapability: { method: "POST", path: () => "/creator/capabilities", required: ["capability_id", "owner", "test_records", "missing_owners", "duplicate_rows"] },
  reviseCapability: { method: "POST", path: (arg) => `/creator/capabilities/${encodeURIComponent(typeof arg === "string" ? arg : arg.capabilityId)}/revise`, required: ["capability_id", "regressions", "improvement_records", "divergence_cases", "paired_runs", "wall_clock_parity"] },
  createSpecialist: { method: "POST", path: () => "/creator/specialists", required: ["agent_id", "domain", "capability_set", "owner_records", "active_workers", "worker_cap", "spawns_beyond_cap"] },
  getCreatorGate: { method: "GET", path: (id) => `/creator/runs/${encodeURIComponent(id)}/gate`, required: ["run_id", "high_severity_findings", "promotions", "refusal_records", "credential_findings", "secret_findings", "high_severity_violations", "exit_code"] },
  getPatternCatalog: { method: "GET", path: () => "/patterns/catalog", required: ["codebase", "catalog_entries", "owners", "review_records", "high_severity_violations"] },
  listGsdPhaseMirrors: { method: "GET", path: () => "/trackers/gsd-phases", required: ["phases_total", "linear_issues", "notion_pages", "duplicate_titles", "sub_issues", "orphaned_sub_issues"] },
  getGraphStatus: { method: "GET", path: () => "/graph/status", required: ["nodes", "predecessor_links", "start_node", "violations", "stalled_nodes", "stalled_unreported", "owners", "active_workers", "worker_cap", "p95_ms"] },
  searchToolShelf: { method: "GET", path: (capability) => `/shelf/search?capability=${encodeURIComponent(capability)}`, required: ["capability", "catalog_rows", "duplicate_rows", "reuse_records", "duplicate_requests", "agents"] },
  listImprovementProposals: { method: "GET", path: () => "/creator/proposals", required: ["sessions_checked", "proposals", "uncounted_gaps", "dangling_links"] },
  getPromotionGate: { method: "GET", path: (id) => `/creator/promotions/${encodeURIComponent(id)}/gate`, required: ["proposal_id", "high_severity_findings", "promotions", "refusal_records", "approval_records", "test_records", "credential_findings", "secret_findings"] },
};

/** @typedef {{baseUrl:string, fetchImpl?:typeof fetch}} ClientOptions */
/** @typedef {Record<string, (arg?:unknown)=>Promise<Record<string, unknown>>>} QualityGateClient */
export class ContractError extends Error {
  constructor(message) {
    super(message);
    this.name = "ContractError";
    this.code = "E-CONTRACT";
  }
}

/**
 * @param {ClientOptions} options
 * @returns {QualityGateClient}
 */
export function createQualityGateClient({ baseUrl, fetchImpl = fetch }) {
  if (!baseUrl) throw new ContractError("baseUrl is required");
  // Strip trailing slashes so root + path never doubles a slash; inputs
  // without a trailing slash resolve byte-identically to before.
  const root = String(baseUrl).replace(/\/+$/, "");
  async function call(op, arg) {
    const def = OPS[op];
    if (!def) throw new ContractError(`unknown operation: ${op}`);
    // COOP/COEP-safe: same-origin credentials only (the fetch default, made
    // explicit); no `mode: "no-cors"`, so opaque responses fail closed below.
    const init = { method: def.method, credentials: "same-origin" };
    if (def.method === "POST") {
      init.headers = { "content-type": "application/json" };
      const payload = op === "reviseCapability" && arg && typeof arg === "object" && "payload" in arg ? arg.payload : arg;
      init.body = JSON.stringify(payload ?? {});
    }
    const res = await fetchImpl(`${root}${def.path(arg)}`, init);
    if (!res.ok) throw new ContractError(`${op} failed: HTTP ${res.status}`);
    const body = await res.json();
    for (const field of def.required) {
      if (!(field in body)) throw new ContractError(`${op} response missing required field: ${field}`);
    }
    return body;
  }
  return Object.freeze({
    getQualityGate: (gateId) => call("getQualityGate", gateId),
    getParityStatus: (module) => call("getParityStatus", module),
    getSweepStatus: (sweepId) => call("getSweepStatus", sweepId),
    getWipInventory: () => call("getWipInventory"),
    getCiVerdict: (prNumber) => call("getCiVerdict", prNumber),
    getEngineDefault: () => call("getEngineDefault"),
    getGraphInventory: () => call("getGraphInventory"),
    getWireCodes: () => call("getWireCodes"),
    submitDispatch: (payload) => call("submitDispatch", payload),
    waitDispatch: (taskId) => call("waitDispatch", taskId),
    getPackParity: (packId) => call("getPackParity", packId),
    getEngineSelector: () => call("getEngineSelector"),
    validateGraph: () => call("validateGraph"),
    computeReadyOrder: (payload) => call("computeReadyOrder", payload),
    getBindings: () => call("getBindings"),
    getParityCoverage: () => call("getParityCoverage"),
    submitOrchestrate: (payload) => call("submitOrchestrate", payload),
    getQualityCrates: () => call("getQualityCrates"),
    listTrackerMirrors: () => call("listTrackerMirrors"),
    getParentLinks: () => call("getParentLinks"),
    getLockManifestStatus: () => call("getLockManifestStatus"),
    getPatternGateVerdict: () => call("getPatternGateVerdict"),
    getSchedulerReady: () => call("getSchedulerReady"),
    recomputeReadyOrder: (payload) => call("recomputeReadyOrder", payload),
    submitCreatorRequest: (payload) => call("submitCreatorRequest", payload),
    listCreatorGaps: () => call("listCreatorGaps"),
    registerCapability: (payload) => call("registerCapability", payload),
    reviseCapability: (capabilityId, payload) => call("reviseCapability", { capabilityId, payload }),
    createSpecialist: (payload) => call("createSpecialist", payload),
    getCreatorGate: (runId) => call("getCreatorGate", runId),
    getPatternCatalog: () => call("getPatternCatalog"),
    listGsdPhaseMirrors: () => call("listGsdPhaseMirrors"),
    getGraphStatus: () => call("getGraphStatus"),
    searchToolShelf: (capability) => call("searchToolShelf", capability),
    listImprovementProposals: () => call("listImprovementProposals"),
    getPromotionGate: (proposalId) => call("getPromotionGate", proposalId),
  });
}

export const OPERATIONS = Object.freeze(Object.keys(OPS));
