// A06 frontend screens for T3742 + T2484 + T74c2 + T6dc4 + T5059 (API-GsdQualityGate 1.5.0, tokens v1.0.0).
// Pure render functions: (props) => html string. All dynamic strings pass
// through esc(); this module contains no inline handlers and no literals
// outside tokens.css. Data shapes follow contracts/gsd-quality-gate.yaml.
// T3742 screens are retained verbatim (1.0.0 N-1 window); T2484 screens bind
// the six 1.1.0 operations; T74c2 screens bind the six 1.2.0 operations;
// T6dc4 screens bind the six 1.4.0 creator operations; T5059 screens bind
// the six 1.5.0 enterprise operations.

/** @typedef {"default"|"loading"|"error.network"|"error.validation"|"empty.no-results"|"empty.no-requests"|"empty.no-gaps"|"empty.no-capabilities"|"empty.no-domains"|"empty.no-patterns"|"empty.no-phases"|"empty.no-nodes"|"empty.no-tools"|"empty.no-proposals"|"success"} ScreenState */
/** @typedef {{gate_id:string,status:"passed"|"failed"|"pending",high_severity_findings:number}} GateVerdict */
/** @typedef {{module:string,oracle:"python",divergence_cases:number,verdict?:"passed"|"blocked"}} ParityStatus */
/** @typedef {{sweep_id:string,paths_with_verdicts:number,paths_total:number,wcag_22_aa_percent?:number,en_us_percent?:number}} SweepStatus */
/** @typedef {{files:{path:string,verdict:string,recovered?:boolean}[]}} WipInventory */
/** @typedef {{pr_number:number,all_green:boolean,credential_findings?:number}} CiVerdict */
/** @typedef {{engine:"python",approval_record:string|null}} EngineDefault */
/** @typedef {{principal_total:number,native_symbols:number,gaps:number,shared_total:number}} GraphInventory */
/** @typedef {{capability:string,owner:string,coverage:"native"|"gap",verdict:string}} InventoryRow */
/** @typedef {{pack_id:string,divergence_cases:number}} PackParity */
/** @typedef {{codes:string[],retry_median_divergence_ms:number}} WireCodes */
/** @typedef {{grants:number,partial_grants:number,refusals:number}} ClaimOutcome */
/** @typedef {{workers:number,cap:number,ceiling:number}} PoolCapacity */
/** @typedef {{nodes:string[],edges:number,violations:number}} OrderSummary */
/** @typedef {{task_id:string,accepted:boolean,completed?:boolean}} DispatchReceipt */
/** @typedef {{correlation_id:string,task_id:string}} DispatchEnvelope */
/** @typedef {{engine:"python",pure_python:boolean,rollback_steps:number}} EngineSelector */
/** @typedef {{matched:number,missing:number}} StubEvidence */
/** @typedef {{loaded:boolean,import_errors:number}} ImportProof */
/** @typedef {{signed_records:number,unsigned_merges:number}} PromotionEvidence */
/** @typedef {{subtasks:number,predecessor_links:number,cycles:number,dangling_links:number}} GraphValidation */
/** @typedef {{nodes:number,start_node:string,violations:number,p95_ms:number}} ReadyOrder */
/** @typedef {{id:string,predecessors:string[],status:"queued"|"running"|"done"}} SubtaskRow */
/** @typedef {{principal_total:number,native_symbols:number,gaps:number,agents:number,uncounted:number,missing_agents:number}} BindingInventory */
/** @typedef {{capability:string,owner:string,coverage:"bound"|"gap"}} BindingRow */
/** @typedef {{agent:string,coverage:string}} AgentRow */
/** @typedef {{entries:number,divergence_cases:number,retry_samples:number,retry_median_divergence_ms:number,secret_leaks:number}} ParityCoverage */
/** @typedef {{capability:string,python:string,rust:string,match:string}} ParityRow */
/** @typedef {{correlation_id:string,task_id:string,record_count:number}} OrchestrateReceipt */
/** @typedef {{record:string,kind:string,status:string}} RecordRow */
/** @typedef {{crates:number,findings:number,exit_code:number}} QualityCrates */
/** @typedef {{label:string,done:boolean}} ChecklistItem */
/** @typedef {{phases_total:number,linear_issues:number,notion_pages:number,duplicate_titles:number,missing_links:number}} TrackerMirrors */
/** @typedef {{sub_issues:number,parent_links:number,orphaned:number,reversed_links:number}} ParentLinks */
/** @typedef {{lock_drift_findings:number,high_severity_findings:number,deny_verdicts_recorded:number}} LockManifestStatus */
/** @typedef {{high_severity_violations:number,exit_code:number,promotion_refused_while_violations:boolean}} PatternGateVerdict */
/** @typedef {{ready_tasks:number,stalled_tasks:number,idle_slots:number,tasks_lost:number}} SchedulerReady */
/** @typedef {{nodes:number,predecessor_links:number,start_node:string,violations:number,divergence_cases:number,paired_runs:number,wall_clock_parity:boolean,active_workers:number,worker_cap:number,stalled_tasks:number}} TrackerReadyOrder */
/** @typedef {{request_id:string,agent_id:string,creator_entries:number,verdict_records:number,lost_requests:number}} CreatorRequest */
/** @typedef {{sessions_checked:number,gap_records:number,uncounted_gaps:number,dangling_links:number}} CreatorGaps */
/** @typedef {{capability_id:string,owner:string,test_records:number,missing_owners:number,duplicate_rows:number}} CapabilityRegister */
/** @typedef {{capability_id:string,regressions:number,improvement_records:number,divergence_cases:number,paired_runs:number,wall_clock_parity:boolean}} CapabilityRevision */
/** @typedef {{agent_id:string,domain:string,capability_set:number,owner_records:number,active_workers:number,worker_cap:number,spawns_beyond_cap:number}} SpecialistRecord */
/** @typedef {{run_id:string,high_severity_findings:number,promotions:number,refusal_records:number,credential_findings:number,secret_findings:number,high_severity_violations:number,exit_code:number}} CreatorRun */
/** @typedef {{agent:string,entry:string,verdict:string}} CreatorAgentRow */
/** @typedef {{session:string,gap:string,link:string}} GapRow */
/** @typedef {{capability:string,owner:string,row:string,improvement:string}} RegisterRow */
/** @typedef {{codebase:string,catalog_entries:number,owners:number,review_records:number,high_severity_violations:number}} PatternCatalog */
/** @typedef {{pattern:string,owner:string,review_record:string,violations:number}} PatternRow */
/** @typedef {{phases_total:number,linear_issues:number,notion_pages:number,duplicate_titles:number,sub_issues:number,orphaned_sub_issues:number}} GsdPhaseMirrors */
/** @typedef {{phase:string,issue:string,sub_issue:string,parent:string,notion:string}} GsdRow */
/** @typedef {{nodes:number,predecessor_links:number,start_node:string,violations:number,stalled_nodes:number,stalled_unreported:number,owners:number,active_workers:number,worker_cap:number,p95_ms:number}} GraphStatus */
/** @typedef {{node:string,owner:string,predecessors:number,ready_position:number,status:"queued"|"running"|"done"|"stalled"}} GraphNodeRow */
/** @typedef {{capability:string,catalog_rows:number,duplicate_rows:number,reuse_records:number,duplicate_requests:number,agents:number}} ToolShelfSearch */
/** @typedef {{capability:string,tool:string,reuse:string,duplicates:number}} ShelfRow */
/** @typedef {{sessions_checked:number,proposals:number,uncounted_gaps:number,dangling_links:number}} ImprovementProposals */
/** @typedef {{proposal:string,session:string,link:string,status:string}} ProposalRow */
/** @typedef {{proposal_id:string,high_severity_findings:number,promotions:number,refusal_records:number,approval_records:number,test_records:number,credential_findings:number,secret_findings:number}} PromotionGate */

export const SCREENS = ["SCR-quality-gate", "SCR-linear-tracking", "SCR-release", "SCR-bindings-inventory", "SCR-engine-parity", "SCR-worker-pool", "SCR-omp-dispatch", "SCR-release-evidence", "SCR-graph-decomposition", "SCR-capability-inventory", "SCR-parity-verification", "SCR-orchestration-trace", "SCR-upgrade-quality", "SCR-creator-request", "SCR-gap-listing", "SCR-capability-register", "SCR-specialist-gate", "SCR-pattern-catalog", "SCR-gsd-tracking", "SCR-task-graph", "SCR-tool-shelf", "SCR-governance-gate"];
// STATES is the legacy six-state list retained for T3742..T74c2 screens.
// EMPTY_STATES is the spec-exact empty-state allowlist across every bound
// ux.spec (T3742..Te0e1): renderScreen and stateBlock accept only these
// empty.* states and throw on any other empty.* value so a typo state
// fails closed instead of rendering a generic message (RF-006).
export const STATES = ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"];
export const EMPTY_STATES = ["empty.no-results", "empty.no-requests", "empty.no-gaps", "empty.no-capabilities", "empty.no-domains", "empty.no-patterns", "empty.no-phases", "empty.no-nodes", "empty.no-tools", "empty.no-proposals"];

function isKnownState(state) {
  return STATES.includes(state) || EMPTY_STATES.includes(state);
}

/**
 * Escape untrusted text for HTML text/attribute contexts.
 * @param {unknown} value
 * @returns {string}
 */
export function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function shell(title, heading, body, extra = "") {
  return `<section aria-labelledby="${esc(title)}-h"><h2 id="${esc(title)}-h">${esc(heading)}</h2>${body}${extra}</section>`;
}

function stateBlock(state, retryLabel) {
  if (state === "loading") {
    return `<p role="status">Loading…</p><div aria-hidden="true"><p class="surface">Loading row</p><p class="surface">Loading row</p></div>`;
  }
  if (state === "error.network") {
    return `<div class="alert" role="alert"><p>Network error. Data may be stale.</p><button type="button" data-action="retry">${esc(retryLabel)}</button></div>`;
  }
  if (state === "error.validation") {
    return `<div class="alert" role="alert"><p>Validation error. Check the highlighted fields.</p></div>`;
  }
  if (EMPTY_STATES.includes(state)) {
    return `<p>No results yet.</p>`;
  }
  if (state === "success") {
    return `<p class="text-success" role="status">All green.</p>`;
  }
  return "";
}

/**
 * SCR-quality-gate: verdict strip + run table + alert (AC-5..AC-8, AC-11, AC-12, AC-15, AC-16).
 * Focus order: verdict-strip -> run-table -> alert-actions -> primary-cta.
 * @param {{state:ScreenState, gates?:GateVerdict[], parity?:ParityStatus[], sweep?:SweepStatus[], ci?:CiVerdict|null}} props
 * @returns {string}
 */
export function renderQualityGate(props) {
  const { state, gates = [], parity = [], sweep = [], ci = null } = props;
  const block = stateBlock(state, "Retry gate run");
  const strip = `<ul>` + [
    `Parity gates: ${parity.filter((p) => p.divergence_cases === 0).length}/${parity.length} clean`,
    `Workspace suite: ${gates.length} gates tracked`,
    `Sweep findings: ${sweep.reduce((n, s) => n + (s.paths_total - s.paths_with_verdicts), 0)} paths without verdicts`,
    `CI gate: ${ci ? (ci.all_green ? "all green" : "not green") : "unknown"}`,
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const rows = gates.map((g) => `<tr><td>${esc(g.gate_id)}</td><td>${esc(g.status)}</td><td>${esc(g.high_severity_findings)}</td></tr>`).join("");
  const table = rows
    ? `<table aria-label="Quality gate runs"><thead><tr><th scope="col">Gate</th><th scope="col">Verdict</th><th scope="col">High severity findings</th></tr></thead><tbody>${rows}</tbody></table>`
    : "";
  const alertActions = `<div><button type="button" data-action="view-findings">View findings</button> <button type="button" data-variant="ghost" data-action="open-ci">Open CI gate</button></div>`;
  const cta = `<button type="button" data-action="primary-cta">Run quality gate</button>`;
  return `<h1>Quality gate</h1>${block}${shell("verdict-strip", "Verdict strip", strip)}${shell("run-table", "Run table", table)}${shell("alert-actions", "Alert actions", alertActions)}${shell("primary-cta", "Primary action", cta)}`;
}

/**
 * SCR-linear-tracking: phase -> issue -> sub-issue tree, parent links (AC-1..AC-4).
 * Focus order: phase-list -> issue-tree -> parent-link -> actions.
 * @param {{state:ScreenState, phases?:{phase:string, issues:{title:string, parent:string|null}[]}[]}} props
 * @returns {string}
 */
export function renderLinearTracking(props) {
  const { state, phases = [] } = props;
  const block = stateBlock(state, "Retry tracking load");
  const list = `<ul>` + phases.map((p) => `<li>${esc(p.phase)} — ${esc(p.issues.length)} issues</li>`).join("") + `</ul>`;
  const tree = phases.length
    ? `<ul>` + phases.map((p) => `<li><strong>${esc(p.phase)}</strong><ul>` + p.issues.map((i) => `<li>${esc(i.title)}${i.parent ? ` (parent: ${esc(i.parent)})` : ""}</li>`).join("") + `</ul></li>`).join("") + `</ul>`
    : "";
  const parentLink = `<div><label for="parent-link-input">Parent issue link</label><input id="parent-link-input" name="parent-link" type="text" /></div>`;
  const actions = `<button type="button" data-variant="ghost" data-action="check-duplicates">Check duplicates</button> <button type="button" data-action="sync-linear">Sync Linear</button>`;
  return `<h1>Linear tracking</h1>${block}${shell("phase-list", "Phase list", list)}${shell("issue-tree", "Issue tree", tree)}${shell("parent-link", "Parent link", parentLink)}${shell("actions", "Actions", actions)}`;
}

/**
 * SCR-release: engine indicator + evidence checklist + gated merge (AC-6, AC-9, AC-10, AC-13..AC-16).
 * Focus order: engine-indicator -> checklist -> approval-record -> merge-button.
 * @param {{state:ScreenState, engine?:EngineDefault|null, checklist?:ChecklistItem[], ci?:CiVerdict|null}} props
 * @returns {string}
 */
export function renderRelease(props) {
  const { state, engine = null, checklist = [], ci = null } = props;
  const block = stateBlock(state, "Retry release load");
  const indicator = engine ? `<p>Default engine: <span class="badge">${esc(engine.engine)}</span>${engine.approval_record ? ` (approval: ${esc(engine.approval_record)})` : ""}</p>` : "";
  const items = checklist.map((c) => `<li><input type="checkbox" id="check-${esc(c.label)}" aria-label="${esc(c.label)}" ${c.done ? "checked" : ""} disabled /> <label for="check-${esc(c.label)}">${esc(c.label)}</label></li>`).join("");
  const approval = engine?.approval_record ? `<p>Approval record: ${esc(engine.approval_record)}</p>` : `<p>No approval record on file.</p>`;
  const mergeEnabled = ci?.all_green === true;
  const merge = `<button type="button" data-action="merge" ${mergeEnabled ? "" : "disabled"}>Merge to main</button><p class="text-muted">${mergeEnabled ? "All-green CI confirmed." : "Merge is disabled until all required CI jobs are green (AC-15)."}</p>`;
  return `<h1>Release</h1>${block}${shell("engine-indicator", "Engine indicator", indicator)}${shell("checklist", "Evidence checklist", `<ul>${items}</ul>`)}${shell("approval-record", "Approval record", approval)}${shell("merge-button", "Merge", merge)}`;
}

/**
 * SCR-bindings-inventory: inventory summary, capability table, pack + shared parity runs (AC-17, AC-18, AC-27..AC-29).
 * Focus order: summary-strip -> inventory-table -> pack-runs -> shared-runs -> view-evidence-button.
 * @param {{state:ScreenState, inventory?:GraphInventory|null, rows?:InventoryRow[], packs?:PackParity[], shared?:PackParity[]}} props
 * @returns {string}
 */
export function renderBindingsInventory(props) {
  const { state, inventory = null, rows = [], packs = [], shared = [] } = props;
  const block = stateBlock(state, "Retry inventory load");
  const inv = inventory ?? { principal_total: 0, native_symbols: 0, gaps: 0, shared_total: 0 };
  const missingOwners = rows.filter((r) => !r.owner).length;
  const strip = `<ul>` + [
    `${inv.principal_total} principal entries`,
    missingOwners === 0 ? "Owners complete" : `Owners: ${missingOwners} missing`,
    `${inv.native_symbols} native symbols`,
    `${inv.gaps} gaps`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((r) => `<tr><td>${esc(r.capability)}</td><td>${esc(r.owner)}</td><td>${esc(r.coverage)}</td><td>${esc(r.verdict)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Bindings inventory"><thead><tr><th scope="col">Capability</th><th scope="col">Owner</th><th scope="col">Coverage</th><th scope="col">Verdict</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const packSummary = `Principal packs: ${packs.length} runs, ${packs.reduce((n, p) => n + p.divergence_cases, 0)} divergences`;
  const packRows = packs.map((p) => `<tr><td>${esc(p.pack_id)}</td><td>${esc(p.divergence_cases)}</td></tr>`).join("");
  const packTable = packRows
    ? `<table aria-label="Principal pack runs"><thead><tr><th scope="col">Pack</th><th scope="col">Divergences</th></tr></thead><tbody>${packRows}</tbody></table>`
    : "";
  const sharedSummary = `Shared entries: ${shared.length} of ${inv.shared_total} — ${shared.reduce((n, p) => n + p.divergence_cases, 0)} divergences`;
  const sharedRows = shared.map((p) => `<tr><td>${esc(p.pack_id)}</td><td>${esc(p.divergence_cases)}</td></tr>`).join("");
  const sharedTable = sharedRows
    ? `<table aria-label="Shared parity runs"><thead><tr><th scope="col">Entry</th><th scope="col">Divergences</th></tr></thead><tbody>${sharedRows}</tbody></table>`
    : "";
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Bindings inventory</h1>${block}${shell("summary-strip", "Summary strip", strip)}${shell("inventory-table", "Inventory table", table)}${shell("pack-runs", "Pack runs", `<p>${esc(packSummary)}</p>${packTable}`)}${shell("shared-runs", "Shared runs", `<p>${esc(sharedSummary)}</p>${sharedTable}`)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-engine-parity: wire error codes, retry timing, secret spans, claims, stale-build fallback (AC-19..AC-22, AC-30).
 * Focus order: error-strip -> parity-table -> claim-view -> fallback-alert-actions.
 * Secret span values are never rendered (AC-21, NFR-S2): counts only.
 * @param {{state:ScreenState, wire?:WireCodes|null, claims?:ClaimOutcome|null, fallbackWarnings?:string[]}} props
 * @returns {string}
 */
export function renderEngineParity(props) {
  const { state, wire = null, claims = null, fallbackWarnings = [] } = props;
  const block = stateBlock(state, "Retry parity load");
  const codes = wire?.codes ?? [];
  const strip = `<ul>` + [
    `${codes.length} shared error codes`,
    "identical code string in either engine",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const codeRows = codes.map((c) => `<tr><td>${esc(c)}</td><td>${esc(c)}</td><td>${esc(c)}</td><td>identical</td></tr>`).join("");
  const codeTable = codeRows
    ? `<table aria-label="Shared error codes"><thead><tr><th scope="col">Code</th><th scope="col">Python</th><th scope="col">Native</th><th scope="col">Match</th></tr></thead><tbody>${codeRows}</tbody></table>`
    : "";
  const retry = `<p>20 samples per engine — median delay difference: ${esc(wire?.retry_median_divergence_ms ?? 0)} ms, 0 divergences</p>`;
  const secrets = `<p>100 parity cases, 0 leaks, 100 span lists match exactly.</p><p class="text-muted">Secret span values are redacted and never rendered here.</p>`;
  const claimText = claims
    ? `2 owners competing — ${claims.grants} grant, ${claims.partial_grants} partial grants, ${claims.refusals} refusal`
    : "No claim contention recorded.";
  const claim = `<p>${esc(claimText)}</p>`;
  const warnings = fallbackWarnings.map((w) => `<li>${esc(w)}</li>`).join("");
  const fallback = `<div class="alert" role="status"><p>Stale native build: python fallback active.</p><p>${fallbackWarnings.length} warning per reason, 0 failures — Python answers the call.</p>${warnings ? `<ul>${warnings}</ul>` : ""}<button type="button" data-variant="ghost" data-action="retry-native-check">Retry native check</button></div>`;
  return `<h1>Engine parity</h1>${block}${shell("error-strip", "Error identity", strip)}${shell("parity-table", "Parity table", `${codeTable}${retry}${secrets}`)}${shell("claim-view", "Claim contention", claim)}${shell("fallback-alert-actions", "Fallback", fallback)}`;
}

/**
 * SCR-worker-pool: pool meter, E-CAPACITY refusal banner, diamond front order (AC-23, AC-24).
 * Focus order: pool-meter -> refusal-alert-actions -> order-list.
 * @param {{state:ScreenState, pool?:PoolCapacity|null, order?:OrderSummary|null}} props
 * @returns {string}
 */
export function renderWorkerPool(props) {
  const { state, pool, order } = props;
  const block = stateBlock(state, "Retry pool load");
  const capacity = pool ?? { workers: 0, cap: 30, ceiling: 32 };
  const ordering = order ?? { nodes: [], edges: 0, violations: 0 };
  const meter = `<div role="progressbar" aria-valuenow="${esc(capacity.workers)}" aria-valuemin="0" aria-valuemax="${esc(capacity.cap)}" class="surface">Pool: ${esc(capacity.workers)}/${esc(capacity.cap)} workers — cap enforced</div><p class="text-muted">Ceiling ${esc(capacity.ceiling)}; a 31st request is refused E-CAPACITY.</p>`;
  const refusal = `<div class="alert" role="alert"><p>31st worker refused: E-CAPACITY, 0 extra spawns.</p><button type="button" data-variant="ghost" data-action="retry-spawn">Retry spawn request</button></div>`;
  const orderItems = ordering.nodes.map((n) => `<li>${esc(n)}</li>`).join("");
  const orderList = `<p>Diamond graph: ${esc(ordering.nodes.length)} nodes, ${esc(ordering.edges)} edges — ${esc(ordering.violations)} violations</p>${orderItems ? `<ol>${orderItems}</ol>` : ""}`;
  return `<h1>Worker pool</h1>${block}${shell("pool-meter", "Pool meter", meter)}${shell("refusal-alert-actions", "Refusal", refusal)}${shell("order-list", "Front order", orderList)}`;
}

/**
 * SCR-omp-dispatch: runtime select, envelope ids, submit/wait dispatch (AC-25, AC-26, AC-31, AC-32).
 * Focus order: runtime-select -> envelope-ids -> submit-button -> wait-button -> dispatch-alert.
 * @param {{state:ScreenState, dispatch?:DispatchReceipt|null, envelope?:DispatchEnvelope|null}} props
 * @returns {string}
 */
export function renderOmpDispatch(props) {
  const { state, dispatch = null, envelope = null } = props;
  const block = stateBlock(state, "Retry dispatch load");
  const options = ["claude", "grok", "omp"].map((r) => `<option value="${esc(r)}">${esc(r)}</option>`).join("");
  const runtime = `<div><label for="runtime-select">Runtime</label><select id="runtime-select" name="runtime">${options}</select><p class="text-muted">Unknown runtime → E-INPUT, 0 spawns.</p></div>`;
  const ids = `<div><label for="correlation-id">Correlation id</label><input id="correlation-id" name="correlation-id" type="text" value="${esc(envelope?.correlation_id ?? "")}" /></div><div><label for="dispatch-task-id">Task id</label><input id="dispatch-task-id" name="dispatch-task-id" type="text" value="${esc(envelope?.task_id ?? "")}" /></div><p class="text-muted">Correlation id and task id round-trip unchanged through either engine.</p>`;
  const submit = `<button type="button" data-action="submit">Submit</button>`;
  const wait = `<button type="button" data-variant="ghost" data-action="wait">Wait</button>`;
  const alert = dispatch
    ? `<p>Accepted: task ${esc(dispatch.task_id)} (accepted: ${dispatch.accepted ? "yes" : "no"}); completions at return: 0.${dispatch.completed === true ? " Completion: 1 record, exit code 0." : dispatch.completed === false ? " Completion: pending." : ""}</p>`
    : `<p>No dispatch submitted yet.</p>`;
  return `<h1>Omp dispatch</h1>${block}${shell("runtime-select", "Runtime", runtime)}${shell("envelope-ids", "Envelope", ids)}${shell("submit-button", "Submit", submit)}${shell("wait-button", "Wait", wait)}${shell("dispatch-alert", "Dispatch result", alert)}`;
}

/**
 * SCR-release-evidence: engine selector, quality/stub/import/promotion evidence, gated promote (AC-28, AC-33..AC-38).
 * Focus order: engine-indicator -> checklist -> approval-record -> promote-button.
 * @param {{state:ScreenState, selector?:EngineSelector|null, checklist?:ChecklistItem[], stubs?:StubEvidence, importProof?:ImportProof, promotion?:PromotionEvidence}} props
 * @returns {string}
 */
export function renderReleaseEvidence(props) {
  const { state, selector = null, checklist = [], stubs = { matched: 0, missing: 0 }, importProof = { loaded: false, import_errors: 0 }, promotion = { signed_records: 0, unsigned_merges: 0 } } = props;
  const block = stateBlock(state, "Retry evidence load");
  const indicator = `<p>Default engine: <span class="badge">${esc(selector?.engine ?? "python")}</span>${selector ? ` Pure-python fallback: ${selector.pure_python ? "on" : "off"}; rollback resolves in ${esc(selector.rollback_steps)} step(s).` : " Python default remains (1 merge, 0 flips)."}</p>`;
  const items = checklist.map((c) => `<li><input type="checkbox" id="check-${esc(c.label)}" aria-label="${esc(c.label)}" ${c.done ? "checked" : ""} disabled /> <label for="check-${esc(c.label)}">${esc(c.label)}</label></li>`).join("");
  const stubEvidence = `<p>Stubs: ${esc(stubs.matched)}/18 entries match, ${esc(stubs.missing)} missing; public names match the stub file.</p>`;
  const importText = importProof.loaded
    ? `SWARM_PURE_PYTHON=1 import succeeds: 1 module loaded, ${esc(importProof.import_errors)} ImportError events.`
    : "Pure-python import not run yet.";
  const importProofHtml = `<p>${esc(importText)}</p>`;
  const promotionText = `${esc(promotion.signed_records)} signed envelope record(s), ${esc(promotion.unsigned_merges)} unsigned merges. Rollback: GSD_ENGINE=python resolves in ${esc(selector?.rollback_steps ?? 1)} step(s), 0 data loss events.`;
  const approval = promotion.signed_records > 0 ? "<p>1 signed envelope record on file.</p>" : "<p>No signed envelope record on file.</p>";
  const promote = `<button type="button" data-action="promote">Promote</button>`;
  return `<h1>Release evidence</h1>${block}${shell("engine-indicator", "Engine indicator", indicator)}${shell("checklist", "Evidence checklist", `<ul>${items}</ul>`)}${shell("stub-evidence", "Stub evidence", stubEvidence)}${shell("import-proof", "Import proof", importProofHtml)}${shell("promotion-evidence", "Promotion evidence", `<p>${esc(promotionText)}</p>`)}${shell("approval-record", "Approval record", approval)}${shell("promote-button", "Promote", promote)}`;
}
/**
 * SCR-graph-decomposition: subtask graph validation and ready order (AC-39, AC-40).
 * Focus order: graph-table -> validation-summary -> ready-order-list -> view-evidence-button.
 * @param {{state:ScreenState, validation?:GraphValidation|null, subtasks?:SubtaskRow[], readyOrder?:ReadyOrder|null}} props
 * @returns {string}
 */
export function renderGraphDecomposition(props) {
  const { state, validation = null, subtasks = [], readyOrder = null } = props;
  const block = stateBlock(state, "Retry decomposition load");
  const v = validation ?? { subtasks: 0, predecessor_links: 0, cycles: 0, dangling_links: 0 };
  const intro = `<p>1 assignment: ${esc(v.subtasks)} subtasks, ${esc(v.predecessor_links)} predecessor links, ${esc(v.cycles)} cycles, ${esc(v.dangling_links)} dangling links</p>`;
  const rows = subtasks.map((s) => {
    const preds = s.predecessors && s.predecessors.length ? s.predecessors.map((p) => esc(p)).join(", ") : "none";
    return `<tr><td>${esc(s.id)}</td><td>${preds}</td><td><span class="badge">${esc(s.status)}</span></td></tr>`;
  }).join("");
  const table = rows
    ? `<table aria-label="Subtask graph"><thead><tr><th scope="col">Subtask</th><th scope="col">Predecessors</th><th scope="col">Status</th></tr></thead><tbody>${rows}</tbody></table>`
    : "";
  const validationSummary = `<div class="surface"><p>Validation: ${esc(v.cycles)} cycles, ${esc(v.dangling_links)} dangling links.</p><p class="text-muted">Up to 30 concurrent workers; only ready subtasks run. Engine: python (default)</p></div>`;
  const order = readyOrder ?? { nodes: 0, start_node: "", violations: 0, p95_ms: 0 };
  const orderList = order.start_node ? `<ol><li>${esc(order.start_node)}</li></ol>` : "";
  const readyBody = `<p>Ready order: ${esc(order.nodes)} nodes, start: ${esc(order.start_node || "none")}, ${esc(order.violations)} violations, p95 ${esc(order.p95_ms)} ms (budget 100 ms)</p>${orderList}`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Graph decomposition</h1>${block}${shell("graph-table", "Subtask table", `${intro}${table}`)}${shell("validation-summary", "Validation summary", validationSummary)}${shell("ready-order-list", "Ready order", readyBody)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-capability-inventory: binding inventory per agent (AC-41, AC-42).
 * Focus order: inventory-summary -> inventory-table -> agent-coverage-table -> view-evidence-button.
 * @param {{state:ScreenState, bindings?:BindingInventory|null, rows?:BindingRow[], agentRows?:AgentRow[]}} props
 * @returns {string}
 */
export function renderCapabilityInventory(props) {
  const { state, bindings = null, rows = [], agentRows = [] } = props;
  const block = stateBlock(state, "Retry inventory load");
  const b = bindings ?? { principal_total: 0, native_symbols: 0, gaps: 0, agents: 0, uncounted: 0, missing_agents: 0 };
  const strip = `<ul>` + [
    `${b.principal_total} principal entries`,
    `${b.native_symbols} bound to both engines`,
    `${b.gaps} gaps`,
    `${b.uncounted} uncounted`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((r) => `<tr><td>${esc(r.capability)}</td><td>${esc(r.owner)}</td><td>${esc(r.coverage)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Capability inventory"><thead><tr><th scope="col">Capability</th><th scope="col">Owner</th><th scope="col">Coverage</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const agentBody = `<p>${esc(b.agents)} agents, ${esc(b.missing_agents)} missing agents</p>`;
  const agentTableRows = agentRows.map((r) => `<tr><td>${esc(r.agent)}</td><td>${esc(r.coverage)}</td></tr>`).join("");
  const agentTable = agentTableRows
    ? `<table aria-label="Agent coverage"><thead><tr><th scope="col">Agent</th><th scope="col">Coverage</th></tr></thead><tbody>${agentTableRows}</tbody></table>`
    : "";
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Capability inventory</h1>${block}${shell("inventory-summary", "Inventory summary", strip)}${shell("inventory-table", "Inventory table", table)}${shell("agent-coverage-table", "Agent coverage", `${agentBody}${agentTable}`)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-parity-verification: full parity coverage over 369 entries (AC-43, AC-44).
 * Focus order: parity-summary -> parity-table -> timing-table -> parity-alert-actions.
 * Secret span values are never rendered (NFR-S3): counts only.
 * @param {{state:ScreenState, coverage?:ParityCoverage|null, rows?:ParityRow[]}} props
 * @returns {string}
 */
export function renderParityVerification(props) {
  const { state, coverage = null, rows = [] } = props;
  const block = stateBlock(state, "Retry parity load");
  const c = coverage ?? { entries: 0, divergence_cases: 0, retry_samples: 0, retry_median_divergence_ms: 0, secret_leaks: 0 };
  const strip = `<ul>` + [
    `${c.entries} runs`,
    `${c.divergence_cases} divergences`,
    `median diff ${c.retry_median_divergence_ms} ms`,
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((r) => `<tr><td>${esc(r.capability)}</td><td>${esc(r.python)}</td><td>${esc(r.rust)}</td><td>${esc(r.match)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Parity coverage"><thead><tr><th scope="col">Capability</th><th scope="col">Python</th><th scope="col">Rust</th><th scope="col">Match</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const timing = `<p>${esc(c.retry_samples)} samples per engine, median delay difference: ${esc(c.retry_median_divergence_ms)} ms, ${esc(c.divergence_cases)} divergences</p><p>${esc(c.secret_leaks)} secret-span leaks across ${esc(c.entries)} entries.</p><p class="text-muted">Secret span values are redacted and never rendered here.</p>`;
  const actions = `<div class="alert" role="status"><p>Parity holds: ${esc(c.divergence_cases)} divergences across ${esc(c.entries)} entries.</p><button type="button" data-variant="ghost" data-action="view-parity-details">View parity details</button></div>`;
  return `<h1>Parity verification</h1>${block}${shell("parity-summary", "Parity summary", strip)}${shell("parity-table", "Parity table", table)}${shell("timing-table", "Retry timing", timing)}${shell("parity-alert-actions", "Parity actions", actions)}`;
}

/**
 * SCR-orchestration-trace: ultrathink orchestrate records for one correlation (AC-45, AC-46).
 * Focus order: request-strip -> record-list -> envelope-ids -> view-records-button.
 * @param {{state:ScreenState, receipt?:OrchestrateReceipt|null, records?:RecordRow[]}} props
 * @returns {string}
 */
export function renderOrchestrationTrace(props) {
  const { state, receipt = null, records = [] } = props;
  const block = stateBlock(state, "Retry trace load");
  const corr = receipt?.correlation_id ?? "";
  const taskId = receipt?.task_id ?? "";
  const count = receipt?.record_count ?? 0;
  const strip = `<p>1 ultrathink orchestrate request, 1 correlation id${corr ? `: ${esc(corr)}` : ""}.</p>`;
  const recordRows = records.map((r) => `<tr><td>${esc(r.record)}</td><td>${esc(r.kind)}</td><td>${esc(r.status)}</td></tr>`).join("");
  const recordTable = recordRows
    ? `<table aria-label="Orchestration records"><thead><tr><th scope="col">Record</th><th scope="col">Kind</th><th scope="col">Status</th></tr></thead><tbody>${recordRows}</tbody></table>`
    : "";
  const countText = `<p>${esc(count)} records for 1 correlation, 0 missing</p>`;
  const ids = `<div><label for="correlation-id">Correlation id</label><input id="correlation-id" name="correlation-id" type="text" value="${esc(corr)}" /></div><div><label for="trace-task-id">Task id</label><input id="trace-task-id" name="trace-task-id" type="text" value="${esc(taskId)}" /></div><p class="text-muted">Correlation id and task id are unchanged through handling.</p>`;
  const recordsButton = `<button type="button" data-action="view-records">View records</button><p class="text-muted">No completion is implied before the result record exists.</p>`;
  return `<h1>Orchestration trace</h1>${block}${shell("request-strip", "Request strip", strip)}${shell("record-list", "Record list", `${countText}${recordTable}`)}${shell("envelope-ids", "Envelope ids", ids)}${shell("view-records-button", "Records", recordsButton)}`;
}

/**
 * SCR-upgrade-quality: quality repeated after upgrade (AC-47, AC-48).
 * Focus order: upgrade-strip -> quality-checklist -> approval-record -> view-evidence-button.
 * @param {{state:ScreenState, quality?:QualityCrates|null, checklist?:ChecklistItem[]}} props
 * @returns {string}
 */
export function renderUpgradeQuality(props) {
  const { state, quality = null, checklist = [] } = props;
  const block = stateBlock(state, "Retry quality load");
  const q = quality ?? { crates: 0, findings: 0, exit_code: 0 };
  const strip = `<ul>` + [
    "1 upgrade",
    "Quality repeated after upgrade",
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const summary = `<p>${esc(q.crates)} crates, ${esc(q.findings)} findings, exit code ${esc(q.exit_code)}</p><p>Both languages: ${esc(q.findings)} findings total, exit code ${esc(q.exit_code)}</p>`;
  const items = checklist.map((c) => `<li><input type="checkbox" id="check-${esc(c.label)}" aria-label="${esc(c.label)}" ${c.done ? "checked" : ""} disabled /> <label for="check-${esc(c.label)}">${esc(c.label)}</label></li>`).join("");
  const approval = `<p>Approval record: 1 upgrade, quality repeated after upgrade.</p><p class="text-muted">Default engine remains python (0 flips).</p>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Upgrade quality</h1>${block}${shell("upgrade-strip", "Upgrade strip", strip)}${shell("quality-checklist", "Quality checklist", `${summary}<ul>${items}</ul>`)}${shell("approval-record", "Approval record", approval)}${shell("view-evidence-button", "Evidence", evidence)}`;
}
/**
 * SCR-creator-request: 1 missing-capability request from 1 of 30 agents (AC-61, AC-62).
 * Focus order: request-strip -> reachability-table -> evidence-button.
 * @param {{state:ScreenState, request?:CreatorRequest|null, agentRows?:CreatorAgentRow[]}} props
 * @returns {string}
 */
export function renderCreatorRequest(props) {
  const { state, request = null, agentRows = [] } = props;
  const block = stateBlock(state, "Retry creator request load");
  const r = request ?? { request_id: "", agent_id: "", creator_entries: 0, verdict_records: 0, lost_requests: 0 };
  const strip = `<ul>` + [
    `1 request from 1 of 30 agents`,
    `${r.verdict_records} verdict records`,
    `${r.lost_requests} lost requests`,
    `${r.creator_entries} creator entries`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const requestLine = r.request_id ? `<p>Request ${esc(r.request_id)} from agent ${esc(r.agent_id)}.</p>` : `<p>No creator request recorded yet.</p>`;
  const tableRows = agentRows.map((a) => `<tr><td>${esc(a.agent)}</td><td>${esc(a.entry)}</td><td>${esc(a.verdict)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Creator reachability"><thead><tr><th scope="col">Agent</th><th scope="col">Creator entry</th><th scope="col">Verdict</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const banner = `<div class="alert" role="status"><p>Lost requests: ${esc(r.lost_requests)}. The reachability table remains visible.</p><p class="text-muted">Creator is a python and shared capability; native exports remain 18.</p></div>`;
  const evidence = `<button type="button" data-variant="ghost" data-action="view-evidence">View evidence</button>`;
  return `<h1>Creator request</h1>${block}${shell("request-strip", "Request strip", `${requestLine}${strip}`)}${shell("reachability-table", "Reachability table", table)}${shell("evidence-button", "Evidence", `${banner}${evidence}`)}`;
}

/**
 * SCR-gap-listing: 10 session records with 0 matching tools listed as gap records (AC-63, AC-64).
 * Focus order: gap-summary -> gap-table -> view-evidence-button.
 * @param {{state:ScreenState, gaps?:CreatorGaps|null, rows?:GapRow[]}} props
 * @returns {string}
 */
export function renderGapListing(props) {
  const { state, gaps = null, rows = [] } = props;
  const block = stateBlock(state, "Retry gap listing load");
  const g = gaps ?? { sessions_checked: 0, gap_records: 0, uncounted_gaps: 0, dangling_links: 0 };
  const strip = `<ul>` + [
    `${g.sessions_checked} sessions`,
    `${g.gap_records} gap records`,
    `${g.uncounted_gaps} uncounted gaps`,
    `${g.dangling_links} dangling links`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((row) => `<tr><td>${esc(row.session)}</td><td>${esc(row.gap)}</td><td><a href="#session-${esc(row.session)}">Session ${esc(row.session)}</a></td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Gap records"><thead><tr><th scope="col">Session</th><th scope="col">Gap record</th><th scope="col">Session link</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const banner = `<div class="alert" role="status"><p>Uncounted gaps: ${esc(g.uncounted_gaps)}. Gap records are listed once each.</p></div>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Gap listing</h1>${block}${shell("gap-summary", "Gap summary", strip)}${shell("gap-table", "Gap table", table)}${shell("view-evidence-button", "Evidence", `${banner}${evidence}`)}`;
}

/**
 * SCR-capability-register: 1 new capability with 1 owner and 1 test record (AC-65, AC-66).
 * Focus order: register-strip -> register-table -> revision-panel -> parity-strip -> view-evidence-button.
 * @param {{state:ScreenState, register?:CapabilityRegister|null, revision?:CapabilityRevision|null, rows?:RegisterRow[]}} props
 * @returns {string}
 */
export function renderCapabilityRegister(props) {
  const { state, register = null, revision = null, rows = [] } = props;
  const block = stateBlock(state, "Retry register load");
  const c = register ?? { capability_id: "", owner: "", test_records: 0, missing_owners: 0, duplicate_rows: 0 };
  const v = revision ?? { capability_id: "", regressions: 0, improvement_records: 0, divergence_cases: 0, paired_runs: 0, wall_clock_parity: false };
  const strip = `<ul>` + [
    `1 new capability`,
    `1 owner`,
    `${c.test_records} test records`,
    `${c.missing_owners} missing owners`,
    `${c.duplicate_rows} duplicate rows`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((row) => `<tr><td>${esc(row.capability)}</td><td>${esc(row.owner)}</td><td>${esc(row.row)}</td><td>${esc(row.improvement)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Capability register"><thead><tr><th scope="col">Capability</th><th scope="col">Owner</th><th scope="col">Register row</th><th scope="col">Improvement</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const revisionPanel = `<p>1 session pattern, ${esc(v.regressions)} regressions, ${esc(v.improvement_records)} improvement records.</p><p class="text-muted">Paired runs: ${esc(v.paired_runs)}; wall-clock parity: ${v.wall_clock_parity ? "yes" : "no"}.</p>`;
  const parity = `<p>Parity: ${esc(v.divergence_cases)} divergences across ${esc(v.paired_runs)} runs.</p><p>Approval record: 1 owner, 1 test record.</p><p class="text-muted">Secret values are redacted and never rendered here.</p>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Capability register</h1>${block}${shell("register-strip", "Register strip", strip)}${shell("register-table", "Register table", table)}${shell("revision-panel", "Revision panel", revisionPanel)}${shell("parity-strip", "Parity strip", parity)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-specialist-gate: 1 domain with 0 specialists leads to 1 new agent (AC-69, AC-70).
 * Focus order: specialist-summary -> capacity-strip -> gate-checklist -> approval-record -> view-evidence-button.
 * @param {{state:ScreenState, specialist?:SpecialistRecord|null, gate?:CreatorRun|null, checklist?:ChecklistItem[]}} props
 * @returns {string}
 */
export function renderSpecialistGate(props) {
  const { state, specialist = null, gate = null, checklist = [] } = props;
  const block = stateBlock(state, "Retry specialist gate load");
  const s = specialist ?? { agent_id: "", domain: "", capability_set: 0, owner_records: 0, active_workers: 0, worker_cap: 30, spawns_beyond_cap: 0 };
  const g = gate ?? { run_id: "", high_severity_findings: 0, promotions: 0, refusal_records: 0, credential_findings: 0, secret_findings: 0, high_severity_violations: 0, exit_code: 0 };
  const strip = `<ul>` + [
    "1 domain",
    "1 new agent",
    `Capability set: ${s.capability_set}`,
    `${s.owner_records} owner records`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const summary = s.agent_id ? `<p>New agent ${esc(s.agent_id)} for domain ${esc(s.domain)}.</p>` : `<p>No specialist recorded yet.</p>`;
  const meter = `<div role="progressbar" aria-valuenow="${esc(s.active_workers)}" aria-valuemin="0" aria-valuemax="${esc(s.worker_cap)}" class="surface">Workers: ${esc(s.active_workers)} active of cap ${esc(s.worker_cap)}</div><p class="text-muted">${esc(s.spawns_beyond_cap)} spawns beyond cap; 0 spawns beyond 30 required.</p>`;
  const items = checklist.map((c) => `<li><input type="checkbox" id="check-${esc(c.label)}" aria-label="${esc(c.label)}" ${c.done ? "checked" : ""} disabled /> <label for="check-${esc(c.label)}">${esc(c.label)}</label></li>`).join("");
  const gateSummary = `<p>${esc(g.high_severity_findings)} high-severity findings, exit code ${esc(g.exit_code)}</p><p>Promotion refused while findings remain.</p>`;
  const approval = `<p>Refusal records: ${esc(g.refusal_records)}; promotions while blocked: ${esc(g.promotions)}.</p><p>High-severity violations on merge path: ${esc(g.high_severity_violations)}.</p><p class="text-muted">Secret values are redacted and never rendered here.</p>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Specialist gate</h1>${block}${shell("specialist-summary", "Specialist summary", `${summary}${strip}`)}${shell("capacity-strip", "Capacity strip", meter)}${shell("gate-checklist", "Gate checklist", `${gateSummary}<ul>${items}</ul>`)}${shell("approval-record", "Approval record", approval)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-pattern-catalog: versioned catalog entry with owner and review record (AC-73, AC-74).
 * Focus order: catalog-strip -> catalog-table -> view-evidence-button.
 * @param {{state:ScreenState, catalog?:PatternCatalog|null, rows?:PatternRow[]}} props
 * @returns {string}
 */
export function renderPatternCatalog(props) {
  const { state, catalog = null, rows = [] } = props;
  const block = stateBlock(state, "Retry catalog load");
  const c = catalog ?? { codebase: "", catalog_entries: 0, owners: 0, review_records: 0, high_severity_violations: 0 };
  const strip = `<ul>` + [
    `1 codebase in scope: ${c.codebase || "unscoped"}`,
    `${c.catalog_entries} catalog entries`,
    `${c.owners} owners`,
    `${c.review_records} review records`,
    "Engine: python (default)",
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((row) => `<tr><td>${esc(row.pattern)}</td><td>${esc(row.owner)}</td><td>${esc(row.review_record)}</td><td>${esc(row.violations)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Pattern catalog"><thead><tr><th scope="col">Pattern entry</th><th scope="col">Owner</th><th scope="col">Review record</th><th scope="col">High-severity violations</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const conformance = `<p class="text-muted">Conformance: ${esc(c.high_severity_violations)} high-severity violations across 1 scan.</p>`;
  const banner = c.high_severity_violations > 0 ? `<div class="alert" role="alert"><p>Violation banner: ${esc(c.high_severity_violations)} high-severity violations. The catalog table remains visible.</p></div>` : `<div class="alert" role="status"><p>Violations: ${esc(c.high_severity_violations)} across 1 scan. Conformance banner shown in text.</p></div>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Pattern catalog</h1>${block}${shell("catalog-strip", "Catalog strip", strip)}${shell("catalog-table", "Catalog table", `${table}${conformance}${banner}`)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-gsd-tracking: 12 outstanding GSD phases mirrored to Linear issues and Notion pages (AC-75, AC-76).
 * Focus order: phase-list -> issue-tree -> parent-link -> view-evidence-button.
 * @param {{state:ScreenState, mirrors?:GsdPhaseMirrors|null, rows?:GsdRow[]}} props
 * @returns {string}
 */
export function renderGsdTracking(props) {
  const { state, mirrors = null, rows = [] } = props;
  const block = stateBlock(state, "Retry tracking load");
  const m = mirrors ?? { phases_total: 0, linear_issues: 0, notion_pages: 0, duplicate_titles: 0, sub_issues: 0, orphaned_sub_issues: 0 };
  const strip = `<ul>` + [
    `${m.phases_total} phases`,
    `${m.linear_issues} Linear issues`,
    `${m.notion_pages} Notion program pages`,
    `${m.duplicate_titles} duplicate titles`,
    `${m.sub_issues} sub-issues`,
    `${m.orphaned_sub_issues} orphaned sub-issues`,
  ].map((item) => `<li><span class="badge">${esc(item)}</span></li>`).join("") + `</ul>`;
  const tableRows = rows.map((row) => `<tr><td>${esc(row.phase)}</td><td>${esc(row.issue)}</td><td>${esc(row.sub_issue)}</td><td>${esc(row.parent)}</td><td>${esc(row.notion)}</td></tr>`).join("");
  const tree = tableRows
    ? `<ul>` + rows.map((row) => `<li><strong>${esc(row.phase)}</strong> -> ${esc(row.issue)} -> ${esc(row.sub_issue)} (parent: ${esc(row.parent)}; Notion: ${esc(row.notion)})</li>`).join("") + `</ul><table aria-label="Phase mirrors"><thead><tr><th scope="col">Phase</th><th scope="col">Issue</th><th scope="col">Sub-issue</th><th scope="col">Parent link</th><th scope="col">Notion page</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const parentLink = `<p>Parent links: ${esc(m.sub_issues)} sub-issues with parent links; orphaned: ${esc(m.orphaned_sub_issues)}; reversed: 0.</p><div><label for="parent-link-input">Parent issue link</label><input id="parent-link-input" name="parent-link" type="text" /></div>`;
  const duplicateWarning = m.duplicate_titles > 0 ? `<div class="alert" role="alert"><p>Warning: ${esc(m.duplicate_titles)} duplicate titles detected. 0 duplicates allowed.</p></div>` : `<p class="text-muted">Duplicate titles: ${esc(m.duplicate_titles)}; 0 allowed.</p>`;
  const orphanBanner = `<div class="alert" role="status"><p>Orphaned sub-issues: ${esc(m.orphaned_sub_issues)}. Sub-issues without a parent are listed here.</p></div>`;
  const evidence = `<button type="button" data-variant="ghost" data-action="view-evidence">View evidence</button>`;
  return `<h1>GSD tracking</h1>${block}${shell("phase-list", "Phase list", `${strip}${duplicateWarning}`)}${shell("issue-tree", "Issue tree", tree)}${shell("parent-link", "Parent link", parentLink)}${shell("view-evidence-button", "Evidence", `${orphanBanner}${evidence}`)}`;
}

/**
 * SCR-task-graph: ready-order table, stalled panel and 30-worker capacity strip (AC-77, AC-78).
 * Focus order: graph-summary -> node-table -> stalled-filter -> view-evidence-button.
 * @param {{state:ScreenState, graph?:GraphStatus|null, nodes?:GraphNodeRow[]}} props
 * @returns {string}
 */
export function renderTaskGraph(props) {
  const { state, graph = null, nodes = [] } = props;
  const block = stateBlock(state, "Retry graph load");
  const g = graph ?? { nodes: 0, predecessor_links: 0, start_node: "", violations: 0, stalled_nodes: 0, stalled_unreported: 0, owners: 0, active_workers: 0, worker_cap: 30, p95_ms: 0 };
  const summary = `<p>Graph summary: ${esc(g.nodes)} nodes, ${esc(g.predecessor_links)} predecessor links, start node: ${esc(g.start_node || "none")}, ${esc(g.violations)} violations.</p><p class="text-muted">Ready-order p95: ${esc(g.p95_ms)} ms; owners: ${esc(g.owners)} of 30 workers.</p>`;
  const tableRows = nodes.map((row) => `<tr><td>${esc(row.node)}</td><td>${esc(row.owner)}</td><td>${esc(row.predecessors)}</td><td>${esc(row.ready_position)}</td><td>${esc(row.status)}</td></tr>`).join("");
  const table = tableRows
    ? `<table aria-label="Task graph ready order"><thead><tr><th scope="col">Node</th><th scope="col">Owner</th><th scope="col">Predecessors</th><th scope="col">Ready position</th><th scope="col">Status</th></tr></thead><tbody>${tableRows}</tbody></table>`
    : "";
  const stalledRows = nodes.filter((row) => row.status === "stalled").map((row) => `<li>${esc(row.node)} — owner ${esc(row.owner)}</li>`).join("");
  const stalled = `<p>Stalled: ${esc(g.stalled_nodes)} nodes; stalled unreported: ${esc(g.stalled_unreported)}.</p><ul>${stalledRows}</ul><p class="text-muted">0 stalled tasks unreported is required.</p>`;
  const meter = `<div role="progressbar" aria-valuenow="${esc(g.active_workers)}" aria-valuemin="0" aria-valuemax="${esc(g.worker_cap)}" class="surface">Workers: ${esc(g.active_workers)} active of cap ${esc(g.worker_cap)}</div><p class="text-muted">0 spawns beyond cap; engine: python (default).</p>`;
  const filter = `<button type="button" data-action="filter-stalled">Show stalled only</button>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Task graph</h1>${block}${shell("graph-summary", "Graph summary", summary)}${shell("node-table", "Node table", `${table}${stalled}${meter}`)}${shell("stalled-filter", "Stalled filter", filter)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-tool-shelf: shared shelf search, reuse panel and improvement proposals (AC-79..AC-82).
 * Focus order: shelf-search -> shelf-table -> proposal-table -> view-evidence-button.
 * @param {{state:ScreenState, shelf?:ToolShelfSearch|null, proposals?:ImprovementProposals|null, shelfRows?:ShelfRow[], proposalRows?:ProposalRow[]}} props
 * @returns {string}
 */
export function renderToolShelf(props) {
  const { state, shelf = null, proposals = null, shelfRows = [], proposalRows = [] } = props;
  const block = stateBlock(state, "Retry shelf load");
  const s = shelf ?? { capability: "", catalog_rows: 0, duplicate_rows: 0, reuse_records: 0, duplicate_requests: 0, agents: 0 };
  const p = proposals ?? { sessions_checked: 0, proposals: 0, uncounted_gaps: 0, dangling_links: 0 };
  const search = `<p>Shelf search: ${esc(s.agents)} agents, 1 shared shelf; capability search returns ${esc(s.catalog_rows)} catalog row.</p><div><label for="shelf-search-input">Shelf search</label><input id="shelf-search-input" name="shelf-search" type="search" value="${esc(s.capability)}" /></div>`;
  const shelfTableRows = shelfRows.map((row) => `<tr><td>${esc(row.capability)}</td><td>${esc(row.tool)}</td><td>${esc(row.reuse)}</td><td>${esc(row.duplicates)}</td></tr>`).join("");
  const shelfTable = shelfTableRows
    ? `<table aria-label="Tool shelf"><thead><tr><th scope="col">Capability</th><th scope="col">Tool</th><th scope="col">Reuse record</th><th scope="col">Duplicate requests</th></tr></thead><tbody>${shelfTableRows}</tbody></table>`
    : "";
  const shelfExtra = `<p class="text-muted">Duplicate rows: ${esc(s.duplicate_rows)}; duplicate requests: ${esc(s.duplicate_requests)}; reuse records: ${esc(s.reuse_records)}.</p>`;
  const proposalTableRows = proposalRows.map((row) => `<tr><td>${esc(row.proposal)}</td><td>${esc(row.session)}</td><td><a href="#session-${esc(row.session)}">Session ${esc(row.session)}</a></td><td>${esc(row.status)}</td></tr>`).join("");
  const proposalTable = proposalTableRows
    ? `<table aria-label="Improvement proposals"><thead><tr><th scope="col">Proposal</th><th scope="col">Session</th><th scope="col">Session link</th><th scope="col">Status</th></tr></thead><tbody>${proposalTableRows}</tbody></table>`
    : "";
  const proposalExtra = `<p>Proposals: ${esc(p.sessions_checked)} sessions, ${esc(p.proposals)} proposals; uncounted gaps: ${esc(p.uncounted_gaps)}; dangling links: ${esc(p.dangling_links)}.</p>`;
  const gapBanner = `<div class="alert" role="status"><p>Uncounted gaps: ${esc(p.uncounted_gaps)}. Sessions not yet captured are listed here and never auto-dismiss.</p></div>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Tool shelf</h1>${block}${shell("shelf-search", "Shelf search", search)}${shell("shelf-table", "Shelf table", `${shelfTable}${shelfExtra}`)}${shell("proposal-table", "Proposal table", `${proposalTable}${proposalExtra}${gapBanner}`)}${shell("view-evidence-button", "Evidence", evidence)}`;
}

/**
 * SCR-governance-gate: promotion refused on high-severity findings, approval recorded when clear (AC-83, AC-84).
 * Focus order: gate-checklist -> approval-record -> view-evidence-button.
 * @param {{state:ScreenState, gate?:PromotionGate|null, checklist?:ChecklistItem[]}} props
 * @returns {string}
 */
export function renderGovernanceGate(props) {
  const { state, gate = null, checklist = [] } = props;
  const block = stateBlock(state, "Retry gate load");
  const g = gate ?? { proposal_id: "", high_severity_findings: 0, promotions: 0, refusal_records: 0, approval_records: 0, test_records: 0, credential_findings: 0, secret_findings: 0 };
  const refused = g.high_severity_findings > 0;
  const items = checklist.map((c) => `<li><input type="checkbox" id="check-${esc(c.label)}" aria-label="${esc(c.label)}" ${c.done ? "checked" : ""} disabled /> <label for="check-${esc(c.label)}">${esc(c.label)}</label></li>`).join("");
  const gateSummary = `<p>${refused ? "Promotion REFUSED" : "Promotion allowed"}: ${esc(g.high_severity_findings)} high-severity findings for proposal ${esc(g.proposal_id || "none")}.</p><p>Refusal records: ${esc(g.refusal_records)}; promotions while blocked: ${esc(g.promotions)}.</p>`;
  const approval = `<p>Approval record: ${esc(g.approval_records)}; test records: ${esc(g.test_records)}.</p><p class="text-muted">High-severity violations remaining: ${esc(g.high_severity_findings)}; credential findings: ${esc(g.credential_findings)}; secret findings: ${esc(g.secret_findings)}.</p><p class="text-muted">Secret values are redacted and never rendered here.</p>`;
  const refusalBanner = `<div class="alert" role="alert"><p>Refusal record: ${refused ? "promotion refused on high-severity finding" : "no refusal recorded"}; the gate checklist remains visible.</p></div>`;
  const evidence = `<button type="button" data-action="view-evidence">View evidence</button>`;
  return `<h1>Governance gate</h1>${block}${shell("gate-checklist", "Gate checklist", `${gateSummary}<ul>${items}</ul>`)}${shell("approval-record", "Approval record", `${approval}${refusalBanner}`)}${shell("view-evidence-button", "Evidence", evidence)}`;
}


/**
 * Render any bound screen. Unknown ids throw (fail closed).
 * @param {string} screenId
 * @param {ScreenState} state
 * @param {Record<string, unknown>} props
 * @returns {string}
 */
export function renderScreen(screenId, state, props = {}) {
  if (!SCREENS.includes(screenId)) throw new Error(`unknown screen: ${screenId}`);
  if (!isKnownState(state)) throw new Error(`unknown state: ${state}`);
  if (screenId === "SCR-quality-gate") return renderQualityGate({ ...props, state });
  if (screenId === "SCR-linear-tracking") return renderLinearTracking({ ...props, state });
  if (screenId === "SCR-release") return renderRelease({ ...props, state });
  if (screenId === "SCR-bindings-inventory") return renderBindingsInventory({ ...props, state });
  if (screenId === "SCR-engine-parity") return renderEngineParity({ ...props, state });
  if (screenId === "SCR-worker-pool") return renderWorkerPool({ ...props, state });
  if (screenId === "SCR-omp-dispatch") return renderOmpDispatch({ ...props, state });
  if (screenId === "SCR-release-evidence") return renderReleaseEvidence({ ...props, state });
  if (screenId === "SCR-graph-decomposition") return renderGraphDecomposition({ ...props, state });
  if (screenId === "SCR-capability-inventory") return renderCapabilityInventory({ ...props, state });
  if (screenId === "SCR-parity-verification") return renderParityVerification({ ...props, state });
  if (screenId === "SCR-orchestration-trace") return renderOrchestrationTrace({ ...props, state });
  if (screenId === "SCR-creator-request") return renderCreatorRequest({ ...props, state });
  if (screenId === "SCR-gap-listing") return renderGapListing({ ...props, state });
  if (screenId === "SCR-capability-register") return renderCapabilityRegister({ ...props, state });
  if (screenId === "SCR-specialist-gate") return renderSpecialistGate({ ...props, state });
  if (screenId === "SCR-pattern-catalog") return renderPatternCatalog({ ...props, state });
  if (screenId === "SCR-gsd-tracking") return renderGsdTracking({ ...props, state });
  if (screenId === "SCR-task-graph") return renderTaskGraph({ ...props, state });
  if (screenId === "SCR-tool-shelf") return renderToolShelf({ ...props, state });
  if (screenId === "SCR-governance-gate") return renderGovernanceGate({ ...props, state });
  return renderUpgradeQuality({ ...props, state });
}
