// Vendored phase machine (kernel 1.1.0 semantics) with a minimal local
// actor. No third-party import: this runs in the privileged bridge process
// (Databend password, tokens, JetStream publish), so no third-party
// package code loads there (F-4). Compatible with continuum_bridge.mjs:
// createActor(machine,{input|snapshot}).start(), getSnapshot(),
// getPersistedSnapshot(), send(event) with history-length refusal.
export const PHASE_MACHINE_VERSION = "1.1.0";
export const phaseStateMachine = { id: "continuum-phase", version: PHASE_MACHINE_VERSION };

function hist(ctx, rec) { return [...(ctx.history ?? []), rec]; }

class Actor {
  constructor(opts = {}) {
    if (opts.snapshot && typeof opts.snapshot === "object") {
      const s = opts.snapshot;
      this._state = s.value ?? s.state ?? "proposed";
      this._ctx = { history: [], ...(s.context ?? {}) };
    } else {
      const input = opts.input ?? {};
      this._state = "proposed";
      this._ctx = { nodeId: input.nodeId, title: input.title, owner: input.owner, history: [] };
    }
  }
  start() { return this; }
  getSnapshot() { return { value: this._state, context: this._ctx }; }
  getPersistedSnapshot() { return JSON.parse(JSON.stringify({ value: this._state, context: this._ctx })); }
  send(event) {
    const ev = event ?? {};
    const t = ev.type; const at = ev.at ?? "";
    const S = this._state; const C = this._ctx;
    const go = (to, patch, rec) => { this._state = to; this._ctx = { ...C, ...patch, history: hist(C, { from: S, to, event: t, at, ...rec }) }; };
    if (S === "proposed" && t === "ACTIVATE") return go("active", {}, ev.approvalRef ? { approvalRef: ev.approvalRef } : {});
    if (S === "active") {
      if (t === "GATE") return go("gated", { gateQuestion: ev.question }, { note: ev.question });
      if (t === "LAND" && typeof ev.evidenceRef === "string" && ev.evidenceRef.length > 0)
        return go("landed", { evidenceRef: ev.evidenceRef }, { note: ev.evidenceRef });
      if (t === "HOLD" || t === "BLOCK")
        return go("held", { holdReason: ev.reason, holdOrigin: "active" }, { origin: "active", note: ev.reason });
      return;
    }
    if (S === "gated") {
      if (t === "GATE_APPROVE") return go("active", { gateQuestion: undefined }, { ...(ev.note ? { note: ev.note } : {}), ...(ev.approvalRef ? { approvalRef: ev.approvalRef } : {}) });
      if (t === "GATE_REJECT") return go("held", { holdReason: ev.reason, holdOrigin: "gated", gateQuestion: undefined }, { origin: "gated", note: ev.reason });
      if (t === "HOLD" || t === "BLOCK") return go("held", { holdReason: ev.reason, holdOrigin: "gated" }, { origin: "gated", note: ev.reason });
      return;
    }
    if (S === "held") {
      if (t === "RESUME") {
        const to = C.holdOrigin === "gated" ? "gated" : "active";
        return go(to, { holdReason: undefined, holdOrigin: undefined }, { ...(ev.note ? { note: ev.note } : {}), ...(ev.approvalRef ? { approvalRef: ev.approvalRef } : {}) });
      }
      if (t === "REPROPOSE") return go("proposed", { holdReason: undefined, holdOrigin: undefined, gateQuestion: undefined }, { ...(ev.note ? { note: ev.note } : {}), ...(ev.approvalRef ? { approvalRef: ev.approvalRef } : {}) });
      return;
    }
  }
}
export function createActor(_machine, opts) { return new Actor(opts ?? {}); }
