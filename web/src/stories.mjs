// Component catalog for T3742 screens plus T2484, T74c2, T6dc4 and T5059
// Graph Engineering tranches (Storybook-equivalent entry per component state;
// Storybook is not an approved dependency per ADR-0005, so this catalog is
// the consumable surface for A08).
export const COMPONENT_CATALOG = [
  { id: "SCR-quality-gate", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/quality-gate.html", props: ["state", "gates", "parity", "sweep", "ci"] },
  { id: "SCR-linear-tracking", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/linear-tracking.html", props: ["state", "phases"] },
  { id: "SCR-release", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/release.html", props: ["state", "engine", "checklist", "ci"] },
  { id: "SCR-bindings-inventory", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/bindings-inventory.html", props: ["state", "inventory", "rows", "packs", "shared"] },
  { id: "SCR-engine-parity", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/engine-parity.html", props: ["state", "wire", "claims", "fallbackWarnings"] },
  { id: "SCR-worker-pool", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/worker-pool.html", props: ["state", "pool", "order"] },
  { id: "SCR-omp-dispatch", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/omp-dispatch.html", props: ["state", "dispatch", "envelope"] },
  { id: "SCR-release-evidence", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/release-evidence.html", props: ["state", "selector", "checklist", "stubs", "importProof", "promotion"] },
  { id: "SCR-graph-decomposition", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/graph-decomposition.html", props: ["state", "validation", "subtasks", "readyOrder"] },
  { id: "SCR-capability-inventory", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/capability-inventory.html", props: ["state", "bindings", "rows", "agentRows"] },
  { id: "SCR-parity-verification", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/parity-verification.html", props: ["state", "coverage", "rows"] },
  { id: "SCR-orchestration-trace", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/orchestration-trace.html", props: ["state", "receipt", "records"] },
  { id: "SCR-upgrade-quality", states: ["default", "loading", "error.network", "error.validation", "empty.no-results", "success"], page: "web/screens/upgrade-quality.html", props: ["state", "quality", "checklist"] },
  { id: "SCR-creator-request", states: ["default", "loading", "error.network", "error.validation", "empty.no-requests", "success"], page: "web/screens/creator-request.html", props: ["state", "request", "agentRows"] },
  { id: "SCR-gap-listing", states: ["default", "loading", "error.network", "error.validation", "empty.no-gaps", "success"], page: "web/screens/gap-listing.html", props: ["state", "gaps", "rows"] },
  { id: "SCR-capability-register", states: ["default", "loading", "error.network", "error.validation", "empty.no-capabilities", "success"], page: "web/screens/capability-register.html", props: ["state", "register", "revision", "rows"] },
  { id: "SCR-specialist-gate", states: ["default", "loading", "error.network", "error.validation", "empty.no-domains", "success"], page: "web/screens/specialist-gate.html", props: ["state", "specialist", "gate", "checklist"] },
  { id: "SCR-pattern-catalog", states: ["default", "loading", "error.network", "error.validation", "empty.no-patterns", "success"], page: "web/screens/pattern-catalog.html", props: ["state", "catalog", "rows"] },
  { id: "SCR-gsd-tracking", states: ["default", "loading", "error.network", "error.validation", "empty.no-phases", "success"], page: "web/screens/gsd-tracking.html", props: ["state", "mirrors", "rows"] },
  { id: "SCR-task-graph", states: ["default", "loading", "error.network", "error.validation", "empty.no-nodes", "success"], page: "web/screens/task-graph.html", props: ["state", "graph", "nodes"] },
  { id: "SCR-tool-shelf", states: ["default", "loading", "error.network", "error.validation", "empty.no-tools", "empty.no-proposals", "success"], page: "web/screens/tool-shelf.html", props: ["state", "shelf", "proposals", "shelfRows", "proposalRows"] },
  { id: "SCR-governance-gate", states: ["default", "loading", "error.network", "error.validation", "empty.no-proposals", "success"], page: "web/screens/governance-gate.html", props: ["state", "gate", "checklist"] },
];
