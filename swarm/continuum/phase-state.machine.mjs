// Vendored from the estate Graph Phase Continuum kernel (@continuum/kernel 1.0.0): the phase machine, transpiled.
// Loaded only by continuum_bridge.mjs, which runs only when the mirror is enabled.
import { assign, setup } from "xstate";
export const PHASE_MACHINE_VERSION = "1.1.0";
export const phaseStateMachine = setup({
  types: {
    context: {},
    events: {},
    input: {}
  },
  guards: {
    hasEvidence: ({ event }) => event.type === "LAND" && typeof event.evidenceRef === "string" && event.evidenceRef.length > 0,
    holdOriginIsGated: ({ context }) => context.holdOrigin === "gated"
  },
  actions: {
    recordActivate: assign(({ context, event }) => ({
      history: [
        ...context.history,
        { from: "proposed", to: "active", event: event.type, at: event.type === "ACTIVATE" ? event.at : "" }
      ]
    })),
    recordGate: assign(({ context, event }) => ({
      gateQuestion: event.type === "GATE" ? event.question : context.gateQuestion,
      history: [
        ...context.history,
        {
          from: "active",
          to: "gated",
          event: event.type,
          at: event.type === "GATE" ? event.at : "",
          ...event.type === "GATE" ? { note: event.question } : {}
        }
      ]
    })),
    recordGateApprove: assign(({ context, event }) => ({
      gateQuestion: undefined,
      history: [
        ...context.history,
        {
          from: "gated",
          to: "active",
          event: event.type,
          at: event.type === "GATE_APPROVE" ? event.at : "",
          ...event.type === "GATE_APPROVE" && event.note ? { note: event.note } : {}
        }
      ]
    })),
    recordGateReject: assign(({ context, event }) => ({
      holdReason: event.type === "GATE_REJECT" ? event.reason : context.holdReason,
      holdOrigin: "gated",
      gateQuestion: undefined,
      history: [
        ...context.history,
        {
          from: "gated",
          to: "held",
          event: event.type,
          at: event.type === "GATE_REJECT" ? event.at : "",
          origin: "gated",
          ...event.type === "GATE_REJECT" ? { note: event.reason } : {}
        }
      ]
    })),
    recordLand: assign(({ context, event }) => ({
      evidenceRef: event.type === "LAND" ? event.evidenceRef : context.evidenceRef,
      history: [
        ...context.history,
        {
          from: "active",
          to: "landed",
          event: event.type,
          at: event.type === "LAND" ? event.at : "",
          ...event.type === "LAND" ? { note: event.evidenceRef } : {}
        }
      ]
    })),
    recordHoldFromActive: assign(({ context, event }) => ({
      holdReason: event.type === "HOLD" || event.type === "BLOCK" ? event.reason : context.holdReason,
      holdOrigin: "active",
      history: [
        ...context.history,
        {
          from: "active",
          to: "held",
          event: event.type,
          at: event.type === "HOLD" || event.type === "BLOCK" ? event.at : "",
          origin: "active",
          ...event.type === "HOLD" || event.type === "BLOCK" ? { note: event.reason } : {}
        }
      ]
    })),
    recordHoldFromGated: assign(({ context, event }) => ({
      holdReason: event.type === "HOLD" || event.type === "BLOCK" ? event.reason : context.holdReason,
      holdOrigin: "gated",
      history: [
        ...context.history,
        {
          from: "gated",
          to: "held",
          event: event.type,
          at: event.type === "HOLD" || event.type === "BLOCK" ? event.at : "",
          origin: "gated",
          ...event.type === "HOLD" || event.type === "BLOCK" ? { note: event.reason } : {}
        }
      ]
    })),
    recordResumeToActive: assign(({ context, event }) => ({
      holdReason: undefined,
      holdOrigin: undefined,
      history: [
        ...context.history,
        {
          from: "held",
          to: "active",
          event: event.type,
          at: event.type === "RESUME" ? event.at : "",
          ...event.type === "RESUME" && event.note ? { note: event.note } : {}
        }
      ]
    })),
    recordResumeToGated: assign(({ context, event }) => ({
      holdReason: undefined,
      holdOrigin: undefined,
      history: [
        ...context.history,
        {
          from: "held",
          to: "gated",
          event: event.type,
          at: event.type === "RESUME" ? event.at : "",
          ...event.type === "RESUME" && event.note ? { note: event.note } : {}
        }
      ]
    })),
    recordRepropose: assign(({ context, event }) => ({
      holdReason: undefined,
      holdOrigin: undefined,
      gateQuestion: undefined,
      history: [
        ...context.history,
        {
          from: "held",
          to: "proposed",
          event: event.type,
          at: event.type === "REPROPOSE" ? event.at : "",
          ...event.type === "REPROPOSE" && event.note ? { note: event.note } : {}
        }
      ]
    }))
  }
}).createMachine({
  id: "continuum-phase",
  initial: "proposed",
  context: ({ input }) => ({
    nodeId: input.nodeId,
    title: input.title,
    owner: input.owner,
    history: []
  }),
  states: {
    proposed: {
      on: {
        ACTIVATE: { target: "active", actions: "recordActivate" }
      }
    },
    active: {
      on: {
        GATE: { target: "gated", actions: "recordGate" },
        LAND: { target: "landed", guard: "hasEvidence", actions: "recordLand" },
        HOLD: { target: "held", actions: "recordHoldFromActive" },
        BLOCK: { target: "held", actions: "recordHoldFromActive" }
      }
    },
    gated: {
      on: {
        GATE_APPROVE: { target: "active", actions: "recordGateApprove" },
        GATE_REJECT: { target: "held", actions: "recordGateReject" },
        HOLD: { target: "held", actions: "recordHoldFromGated" },
        BLOCK: { target: "held", actions: "recordHoldFromGated" }
      }
    },
    held: {
      on: {
        RESUME: [
          { target: "gated", guard: "holdOriginIsGated", actions: "recordResumeToGated" },
          { target: "active", actions: "recordResumeToActive" }
        ],
        REPROPOSE: { target: "proposed", actions: "recordRepropose" }
      }
    },
    landed: {
      type: "final"
    }
  }
});
