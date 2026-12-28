// One task as an actor over task-state.machine.mjs: idempotent events and a JSON snapshot that survives a restart.
import { createActor } from "xstate";
import { TASK_MACHINE_VERSION, taskStateMachine, taskStateOf } from "./task-state.machine.mjs";

/**
 * @param options.taskId   the task this actor models (ignored when `persisted` is given)
 * @param options.gates    gates that must pass before APPROVE (ignored when `persisted` is given)
 * @param options.persisted a value returned by `persist()`, possibly after a JSON round trip
 */
export function createTaskActor({ taskId, gates, persisted } = {}) {
  if (persisted !== undefined && persisted.version !== TASK_MACHINE_VERSION) {
    throw new Error(`task snapshot is from machine ${persisted.version}, this is ${TASK_MACHINE_VERSION}`);
  }
  const actor = createActor(taskStateMachine, {
    input: { taskId, gates },
    ...(persisted === undefined ? {} : { snapshot: persisted.snapshot }),
  }).start();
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
      if (!actor.getSnapshot().can(event)) return "refused";
      actor.send(event);
      seen.add(event.id);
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
