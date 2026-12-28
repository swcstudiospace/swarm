// One task as an actor over task-state.machine.mjs: idempotent events and a JSON snapshot that survives a restart.
import { createActor } from "xstate";
import { TASK_MACHINE_VERSION, taskStateMachine, taskStateOf } from "./task-state.machine.mjs";

/** Applied event ids remembered for redelivery. An older redelivery is judged by the chart again, which has no self-loops. */
export const SEEN_LIMIT = 1024;

/**
 * @param options.taskId   the task this actor models; on restore, if given, it must match the snapshot
 * @param options.gates    gates that must pass before APPROVE; on restore, if given, they must match the snapshot
 * @param options.persisted a value returned by `persist()`, possibly after a JSON round trip
 */
export function createTaskActor({ taskId, gates, persisted } = {}) {
  if (persisted !== undefined && persisted.version !== TASK_MACHINE_VERSION) {
    throw new Error(`task snapshot is from machine ${persisted.version}, this is ${TASK_MACHINE_VERSION}`);
  }
  if (persisted !== undefined) {
    const context = persisted.snapshot?.context;
    if (taskId !== undefined && context?.taskId !== taskId) throw new Error(`task snapshot is for ${context?.taskId}, not ${taskId}`);
    if (gates !== undefined && JSON.stringify(context?.gates) !== JSON.stringify(gates)) throw new Error("task snapshot has other gates");
  }
  const actor = createActor(taskStateMachine, persisted === undefined ? { input: { taskId, gates } } : { snapshot: persisted.snapshot }).start();
  const seen = new Set(persisted?.seen);

  return {
    get state() {
      return taskStateOf(actor.getSnapshot());
    },
    get snapshot() {
      return actor.getSnapshot();
    },
    /**
     * Apply `event` once per `event.id`. An id already applied is a no-op (`duplicate`); an event the chart refuses in the
     * current state changes nothing and is not remembered (`refused`), so a later redelivery is judged again.
     */
    send(event) {
      if (typeof event.id !== "string" || event.id === "") throw new TypeError("task event needs a non-empty string id");
      if (seen.has(event.id)) return "duplicate";
      // `can` and `send` run on one thread with nothing between them, so the answer cannot go stale. `can` also accepts
      // a legal event that changes nothing (a second passing verdict), which a before/after comparison would call refused.
      if (!actor.getSnapshot().can(event)) return "refused";
      actor.send(event);
      seen.add(event.id);
      if (seen.size > SEEN_LIMIT) seen.delete(seen.values().next().value);
      return "applied";
    },
    persist() {
      return { version: TASK_MACHINE_VERSION, snapshot: actor.getPersistedSnapshot(), seen: [...seen] };
    },
    stop() {
      actor.stop();
    },
  };
}
