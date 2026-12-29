import { expect, test } from "bun:test";
import { join } from "node:path";
import { createActor } from "xstate";
import { createTaskActor, SEEN_LIMIT } from "../../swarm/continuum/task-actor.mjs";
import {
  EVENT_FOR_STATE,
  GATES,
  runStateOf,
  WAIT_KINDS,
  stateValue,
  taskStateMachine,
  taskStateOf,
} from "../../swarm/continuum/task-state.machine.mjs";

// The expected table is read from the running Python modules, never restated here.
const dump = Bun.spawnSync(
  [
    "python3",
    "-c",
    [
      "import json",
      "from swarm import lifecycle, taskstore as t",
      "print(json.dumps({",
      "  'edges': {s.value: sorted(x.value for x in t.LEGAL_TRANSITIONS.get(s, ())) for s in t.TaskState},",
      "  'gates': sorted({g for gs in t.GATES_BY_RISK.values() for g in gs}),",
      "  'waits': sorted(lifecycle.WAIT_KINDS),",
      "}))",
    ].join("\n"),
  ],
  { cwd: join(import.meta.dir, "..", "..") },
);
if (!dump.success) throw new Error(dump.stderr.toString());
const py = JSON.parse(dump.stdout.toString()) as { edges: Record<string, string[]>; gates: string[]; waits: string[] };
const states = Object.keys(py.edges);
const eventFor = EVENT_FOR_STATE as Record<string, string>;

const at = (state: string) =>
  taskStateMachine.resolveState({
    value: stateValue(state),
    context: { taskId: "T", gates: [], attempt: 0, reworkLoops: 0, reviewRound: 0, retries: [] },
  });

test("the chart accepts exactly the transitions of taskstore.LEGAL_TRANSITIONS", () => {
  const accepted: Record<string, string[]> = {};
  for (const from of states) {
    accepted[from] = [];
    for (const [target, type] of Object.entries(eventFor)) {
      const actor = createActor(taskStateMachine, { snapshot: at(from), input: {} }).start();
      expect(taskStateOf(actor.getSnapshot())).toBe(from);
      const can = actor.getSnapshot().can({ type });
      actor.send({ type });
      expect(taskStateOf(actor.getSnapshot())).toBe(can ? target : from);
      if (can) accepted[from]!.push(target);
      actor.stop();
    }
    accepted[from]!.sort();
  }
  expect(accepted).toEqual(py.edges);
  // Every state that can be entered has an event, and no event names a state taskstore does not know.
  expect(Object.keys(eventFor).sort()).toEqual([...new Set(Object.values(py.edges).flat())].sort());
});

test("gate and wait-kind regions cover the Python gate and wait taxonomies", () => {
  expect([...GATES].sort()).toEqual(py.gates);
  expect([...WAIT_KINDS].sort()).toEqual(py.waits);
});

let n = 0;
const ev = (type: string, extra: Record<string, unknown> = {}) => ({ id: `e${++n}`, type, ...extra });
const key = "test-seal-key";
const verdict = (a: ReturnType<typeof createTaskActor>, gate: string, v: string) =>
  a.send(ev("VERDICT", { gate, verdict: v, round: a.snapshot.context.reviewRound }));
const drive = (actor: ReturnType<typeof createTaskActor>, ...types: string[]) => {
  for (const type of types) expect(actor.send(ev(type))).toBe("applied");
};

test("a redelivered event id is a no-op, also after a restore from JSON", () => {
  const actor = createTaskActor({ taskId: "T1", key });
  const claim = { id: "claim-1", type: "CLAIM" };
  drive(actor, "VALIDATE", "PLAN");
  expect(actor.send(claim)).toBe("applied");
  drive(actor, "BLOCK");
  expect(actor.send(claim)).toBe("duplicate");
  expect(actor.state).toBe("BLOCKED");

  const restored = createTaskActor({ taskId: "T1", key, persisted: JSON.parse(JSON.stringify(actor.persist())) });
  expect(restored.state).toBe("BLOCKED");
  expect(restored.send(claim)).toBe("duplicate");
  expect(restored.state).toBe("BLOCKED");
  expect(restored.send({ id: "claim-2", type: "CLAIM" })).toBe("applied");
  expect(restored.snapshot.context.attempt).toBe(2);
});

test("a restore refuses another task or gate set, and the remembered ids stay bounded", () => {
  const actor = createTaskActor({ taskId: "T5", gates: ["review"], key });
  drive(actor, "VALIDATE", "PLAN", "CLAIM", "START", "SUBMIT");
  for (let i = 0; i < SEEN_LIMIT + 10; i++) expect(verdict(actor, "review", "pass")).toBe("applied");
  const stored = JSON.parse(JSON.stringify(actor.persist()));
  expect(stored.seen).toHaveLength(SEEN_LIMIT);
  expect(() => createTaskActor({ taskId: "T6", key, persisted: stored })).toThrow("T5");
  expect(() => createTaskActor({ key, persisted: stored })).toThrow("T5");
  expect(() => createTaskActor({ taskId: "T5", gates: ["security"], key, persisted: stored })).toThrow("other gates");
  expect(createTaskActor({ taskId: "T5", gates: ["review"], key, persisted: stored }).state).toBe("IN_REVIEW");
});

test("a restore refuses an edited snapshot or one sealed with another key", () => {
  const actor = createTaskActor({ taskId: "T7", gates: ["review"], key });
  drive(actor, "VALIDATE", "PLAN", "CLAIM", "START", "SUBMIT");
  const stored = JSON.parse(JSON.stringify(actor.persist()));
  const forged = structuredClone(stored);
  forged.snapshot.value = { open: { review: "APPROVED" } };
  forged.snapshot.context.gates = [];
  expect(() => createTaskActor({ taskId: "T7", key, persisted: forged })).toThrow("seal");
  expect(() => createTaskActor({ taskId: "T7", key, persisted: { ...stored, mac: undefined } })).toThrow("seal");
  expect(() => createTaskActor({ taskId: "T7", key: "other", persisted: stored })).toThrow("seal");
  expect(() => createTaskActor({ taskId: "T7", persisted: stored })).toThrow("key");
});

test("an earlier round's passing verdict cannot approve after rework, even once its id is forgotten", () => {
  const actor = createTaskActor({ taskId: "T8", gates: ["review"] });
  drive(actor, "VALIDATE", "PLAN", "CLAIM", "START", "SUBMIT");
  const pass = ev("VERDICT", { gate: "review", verdict: "pass", round: actor.snapshot.context.reviewRound });
  expect(actor.send(pass)).toBe("applied");
  drive(actor, "REQUEST_CHANGES", "START", "SUBMIT");
  for (let i = 0; i < SEEN_LIMIT; i++) verdict(actor, "review", "expired");
  expect(actor.send(pass)).toBe("refused");
  expect(actor.send(ev("APPROVE"))).toBe("refused");
});

test("a refused event is judged again on redelivery", () => {
  const actor = createTaskActor({ taskId: "T2" });
  const plan = { id: "plan-1", type: "PLAN" };
  expect(actor.send(plan)).toBe("refused");
  drive(actor, "VALIDATE");
  expect(actor.send(plan)).toBe("applied");
  expect(actor.state).toBe("PLANNED");
});

test("approval waits for every required gate, survives restore, and starts over after rework", () => {
  const actor = createTaskActor({ taskId: "T3", gates: ["review", "quality"], key });
  drive(actor, "VALIDATE", "PLAN", "CLAIM", "START", "SUBMIT");
  expect(verdict(actor, "review", "pass")).toBe("applied");
  expect(actor.send(ev("APPROVE"))).toBe("refused");
  const restored = createTaskActor({ taskId: "T3", key, persisted: JSON.parse(JSON.stringify(actor.persist())) });
  verdict(restored, "quality", "pass");
  verdict(restored, "security", "fail");
  expect(restored.send(ev("APPROVE"))).toBe("refused"); // a failed gate blocks even when not required
  drive(restored, "REQUEST_CHANGES", "START", "SUBMIT");
  expect(restored.send(ev("APPROVE"))).toBe("refused"); // verdicts of the rejected attempt do not carry over
  verdict(restored, "review", "pass");
  verdict(restored, "quality", "pass");
  drive(restored, "APPROVE", "COMPLETE");
  expect(restored.state).toBe("DONE");
  expect(verdict(restored, "review", "fail")).toBe("refused");
});

test("retry history accumulates until work reaches review", () => {
  const actor = createTaskActor({ taskId: "T4" });
  drive(actor, "VALIDATE", "PLAN", "CLAIM", "RETRY", "CLAIM", "START", "FAIL", "RETRY");
  expect(actor.snapshot.context.retries).toEqual([
    { from: "CLAIMED", attempt: 1 },
    { from: "FAILED", attempt: 2 },
  ]);
  drive(actor, "CLAIM", "START", "SUBMIT");
  expect(actor.snapshot.context.retries).toEqual([]);
});

test("a blocked task records what it waits on", () => {
  const actor = createTaskActor({ taskId: "T5" });
  drive(actor, "VALIDATE");
  actor.send(ev("BLOCK", { waitKind: "dependency" }));
  expect(actor.snapshot.matches({ open: { waiting: { BLOCKED: "dependency" } } })).toBe(true);
  actor.send(ev("WAIT", { waitKind: "realm" }));
  expect(actor.snapshot.matches({ open: { waiting: { BLOCKED: "realm" } } })).toBe(true);
  expect(actor.state).toBe("BLOCKED");
});

test("a snapshot from another chart version is refused", () => {
  const persisted = createTaskActor({ taskId: "T6", key }).persist();
  expect(() => createTaskActor({ taskId: "T6", key, persisted: { ...persisted, version: "0" } })).toThrow("task snapshot");
});

test("the chart projects every task state, and a blocked task's wait kind, onto a Python run state", () => {
  const runs = Bun.spawnSync(
    ["python3", "-c", "import json\nfrom swarm.lifecycle import RunState\nprint(json.dumps([s.value for s in RunState]))"],
    { cwd: join(import.meta.dir, "..", "..") },
  );
  const known = JSON.parse(runs.stdout.toString()) as string[];
  for (const state of states) expect(known).toContain(runStateOf(at(state)));
  expect(runStateOf(at("PLANNED"), { depsUnmet: true })).toBe("waiting_dependency");
  expect(runStateOf(at("IN_PROGRESS"), { depsUnmet: true })).toBe("running");

  const actor = createTaskActor({ taskId: "T9" });
  drive(actor, "VALIDATE", "BLOCK");
  expect(runStateOf(actor.snapshot)).toBe("waiting_input");
  for (const kind of ["realm", "foreign", "bus", "plane"]) {
    expect(actor.send(ev("WAIT", { waitKind: kind }))).toBe("applied");
    expect(runStateOf(actor.snapshot)).toBe(`waiting_${kind}`);
  }
  // A plain resolved value without matches() still projects its BLOCKED substate.
  expect(runStateOf({ value: { open: { waiting: { BLOCKED: "foreign" } } } })).toBe("waiting_foreign");
});
