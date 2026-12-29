// Statechart of the task lifecycle in swarm/taskstore.py (XState 5). The SQLite store stays the authority: this chart is the
// conformance/shadow model, proven edge-for-edge against LEGAL_TRANSITIONS by tests/ts/task_statechart.test.ts.
//
//   open
//     intake     CREATED  VALIDATED  PLANNED
//     execution  CLAIMED  IN_PROGRESS  CHANGES_REQUESTED
//     review     IN_REVIEW (parallel: one region per gate)  APPROVED
//     waiting    BLOCKED (substate per wait kind)  FAILED  RETRY  ESCALATED
//   DONE  CANCELLED
import { and, assign, not, or, setup, stateIn } from "xstate";
import chart from "./charts/task.chart.json" with { type: "json" };

export const TASK_MACHINE_VERSION = "1.1.0";
export const GATES = ["review", "quality", "security", "release"];
export const WAIT_KINDS = ["dependency", "input", "realm", "foreign", "bus", "plane"];

/** A transition is requested by naming its target state: one event type per state that can be entered. */
export const EVENT_FOR_STATE = {
  VALIDATED: "VALIDATE",
  PLANNED: "PLAN",
  CLAIMED: "CLAIM",
  IN_PROGRESS: "START",
  IN_REVIEW: "SUBMIT",
  CHANGES_REQUESTED: "REQUEST_CHANGES",
  APPROVED: "APPROVE",
  DONE: "COMPLETE",
  BLOCKED: "BLOCK",
  FAILED: "FAIL",
  RETRY: "RETRY",
  ESCALATED: "ESCALATE",
  CANCELLED: "CANCEL",
};

const PATHS = {
  CREATED: ["open", "intake"],
  VALIDATED: ["open", "intake"],
  PLANNED: ["open", "intake"],
  CLAIMED: ["open", "execution"],
  IN_PROGRESS: ["open", "execution"],
  CHANGES_REQUESTED: ["open", "execution"],
  IN_REVIEW: ["open", "review"],
  APPROVED: ["open", "review"],
  BLOCKED: ["open", "waiting"],
  FAILED: ["open", "waiting"],
  RETRY: ["open", "waiting"],
  ESCALATED: ["open", "waiting"],
  DONE: [],
  CANCELLED: [],
};

/** The nested state value that puts the chart in `taskState` (for `machine.resolveState` when adopting a stored row). */
export function stateValue(taskState) {
  return PATHS[taskState].reduceRight((value, key) => ({ [key]: value }), taskState);
}

/** Down the first branch of a state value to the first taskstore state it names, or its leaf. */
const namedState = (node) => {
  if (node === null || typeof node !== "object") return node;
  const entry = Object.entries(node)[0];
  if (entry === undefined) return node;
  const [key, child] = entry;
  return key in PATHS ? key : namedState(child);
};

/** The taskstore state name of a snapshot. */
export function taskStateOf(snapshot) {
  const node = namedState(snapshot.value);
  if (typeof node !== "string") throw new Error("task snapshot names no state");
  return node;
}

/**
 * The run projection of a snapshot, from the chart's `runStates`. A queued task with unmet dependencies waits on them, and a
 * BLOCKED task that knows what it waits on is in that wait kind's run state. `swarm/dataplane/statechart.py` reads the same
 * table for the shadow.
 */
export function runStateOf(snapshot, { depsUnmet = false } = {}) {
  const state = taskStateOf(snapshot);
  if (depsUnmet && chart.runStates[state] === "queued") return "waiting_dependency";
  // A full XState snapshot answers matches(); a resolved/plain state value (as tests build with at()) may not,
  // so fall back to walking its value to the BLOCKED substate.
  const blockedKind = snapshot?.value?.open?.waiting?.BLOCKED ?? snapshot?.open?.waiting?.BLOCKED;
  const kind = WAIT_KINDS.find((each) =>
    typeof snapshot?.matches === "function"
      ? snapshot.matches({ open: { waiting: { BLOCKED: each } } })
      : blockedKind === each,
  );
  return kind === undefined ? chart.runStates[state] : `waiting_${kind}`;
}

// Bookkeeping beside the state: the attempt and rework counters and the retry history of the current progress window
// (accepted work closes the window, as `TaskStore._retry_cutoff_id` does), all as taskstore keeps them, and the review
// round a gate verdict has to name.
const ACTIONS = {
  CLAIMED: "countAttempt",
  CHANGES_REQUESTED: "countRework",
  IN_REVIEW: ["closeRetryWindow", "countReview"],
  APPROVED: "closeRetryWindow",
  DONE: "closeRetryWindow",
};

const transition = (from, state) => {
  if (state === "RETRY") return { target: "#RETRY", actions: { type: "recordRetry", params: { from } } };
  if (state === "BLOCKED") {
    return [
      ...WAIT_KINDS.map((kind) => ({ guard: ({ event }) => event.waitKind === kind, target: `#BLOCKED.${kind}` })),
      { target: "#BLOCKED" },
    ];
  }
  return {
    target: `#${state}`,
    ...(state === "APPROVED" ? { guard: "gatesSatisfied" } : {}),
    ...(ACTIONS[state] ? { actions: ACTIONS[state] } : {}),
  };
};

/** The `on` map of state `from`: one event per state the chart lets it move to. */
const to = (from) =>
  Object.fromEntries(chart.transitions[from].map((state) => [EVENT_FOR_STATE[state], transition(from, state)]));

const gateRegion = (gate) => {
  const verdict = (value, target) => ({
    // A verdict counts only for the round it was given in: one from before a rework or retry is refused.
    guard: ({ context, event }) => event.round === context.reviewRound && event.gate === gate && event.verdict === value,
    target: `.${target}`,
  });
  return {
    initial: "pending",
    on: { VERDICT: [verdict("pass", "passed"), verdict("fail", "failed"), verdict("expired", "pending")] },
    states: { pending: {}, passed: { id: `gate-${gate}-passed` }, failed: { id: `gate-${gate}-failed` } },
  };
};

export const taskStateMachine = setup({
  guards: {
    // As `TaskStore.missing_gates`: every required gate has passed and no gate, required or not, has failed.
    gatesSatisfied: and(
      GATES.flatMap((gate) => [
        or([({ context }) => !context.gates.includes(gate), stateIn(`#gate-${gate}-passed`)]),
        not(stateIn(`#gate-${gate}-failed`)),
      ]),
    ),
  },
  actions: {
    countAttempt: assign({ attempt: ({ context }) => context.attempt + 1 }),
    countRework: assign({ reworkLoops: ({ context }) => context.reworkLoops + 1 }),
    countReview: assign({ reviewRound: ({ context }) => context.reviewRound + 1 }),
    recordRetry: assign({
      retries: ({ context }, { from }) => [...context.retries, { from, attempt: context.attempt }],
    }),
    closeRetryWindow: assign({ retries: [] }),
  },
}).createMachine({
  id: "swarm-task",
  context: ({ input }) => ({
    taskId: input?.taskId ?? "",
    gates: input?.gates ?? [],
    attempt: 0,
    reworkLoops: 0,
    reviewRound: 0,
    retries: [],
  }),
  initial: "open",
  states: {
    open: {
      initial: "intake",
      states: {
        intake: {
          initial: "CREATED",
          states: {
            CREATED: { id: "CREATED", on: to("CREATED") },
            VALIDATED: { id: "VALIDATED", on: to("VALIDATED") },
            PLANNED: { id: "PLANNED", on: to("PLANNED") },
          },
        },
        execution: {
          initial: "CLAIMED",
          states: {
            CLAIMED: { id: "CLAIMED", on: to("CLAIMED") },
            IN_PROGRESS: { id: "IN_PROGRESS", on: to("IN_PROGRESS") },
            CHANGES_REQUESTED: { id: "CHANGES_REQUESTED", on: to("CHANGES_REQUESTED") },
          },
        },
        review: {
          initial: "IN_REVIEW",
          states: {
            // Re-entry after rework starts every gate region at `pending` again.
            IN_REVIEW: {
              id: "IN_REVIEW",
              type: "parallel",
              on: to("IN_REVIEW"),
              states: Object.fromEntries(GATES.map((gate) => [gate, gateRegion(gate)])),
            },
            APPROVED: { id: "APPROVED", on: to("APPROVED") },
          },
        },
        waiting: {
          initial: "BLOCKED",
          states: {
            BLOCKED: {
              id: "BLOCKED",
              initial: "unspecified",
              on: {
                ...to("BLOCKED"),
                // What the task waits on can become known, or change, while it stays BLOCKED.
                WAIT: WAIT_KINDS.map((kind) => ({ guard: ({ event }) => event.waitKind === kind, target: `.${kind}` })),
              },
              states: Object.fromEntries(["unspecified", ...WAIT_KINDS].map((kind) => [kind, {}])),
            },
            FAILED: { id: "FAILED", on: to("FAILED") },
            RETRY: { id: "RETRY", on: to("RETRY") },
            ESCALATED: { id: "ESCALATED", on: to("ESCALATED") },
          },
        },
      },
    },
    DONE: { id: "DONE", type: "final" },
    CANCELLED: { id: "CANCELLED", type: "final" },
  },
});
