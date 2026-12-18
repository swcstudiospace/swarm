"""Task-level waiting taxonomy (SW-9, SPE-45267).

The explanation layer for `orch_status`: every waiting node in a
run, explained by the project that holds it and the foreign state
attached. The evidence is read from the task's notes, exactly as
the producing layers wrote it — never invented:

- ``notes["foreign_wait"]`` — SW-5's waiting-on-foreign record,
  persisted by the runner when a foreign dispatch stalls
  (kind ``foreign``; project = the executor kind).
- ``notes["sandbox_binding"]`` — the SW-4/X8 child-graph binding;
  a child state in ``realm.REALM_WAITING_STATES`` is a
  waiting-on-realm node (kind ``realm``, project ``realm``).
- ``notes["bus_wait"]`` — an HTIL item pending on the F6 shared
  bus: ``{item_id, project, sla_class, created_s}`` (kind ``bus``;
  the burn is computed with `fsm_map.htil_burn`). Since P-SPE-20 E6
  the record is written by a real publish (`swarm.htil_bus`) and may
  carry the bus identity — ``fingerprint``, ``published``,
  ``due_at``, ``graph_id``, ``node_id`` — surfaced verbatim here.
- ``notes["plane_wait"]`` — a node waiting on an F2 embedding
  plane: ``{plane, state}`` (kind ``plane``, project
  ``substrate``).

The bus/plane note shapes are the record contract this module
defines; their producers (the F6 bus consumer, the F2 recall
path) write them, while the realm and foreign records already
have live producers. Terminal tasks (DONE / CANCELLED) are never
explained — a finished node is not waiting, whatever stale
evidence its notes still carry.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from swarm import fsm_map, realm

_TERMINAL = frozenset({"DONE", "CANCELLED"})


def explain_task(task: Mapping[str, Any], *, now_s: float) -> dict[str, Any] | None:
    """One task's waiting explanation, or None when it is not waiting."""
    notes = task.get("notes_json")
    if not isinstance(notes, Mapping):
        return None
    tid = task.get("task_id")

    foreign = notes.get("foreign_wait")
    if isinstance(foreign, Mapping) and foreign.get("state") == "waiting-on-foreign":
        executor = foreign.get("executor")
        executor = executor if isinstance(executor, Mapping) else {}
        return {
            "task_id": tid,
            "kind": "foreign",
            "project": executor.get("kind") or "foreign",
            "foreign_state": foreign.get("foreign_state"),
            "dispatch_id": foreign.get("dispatch_id"),
            "target": executor.get("target"),
            "claimed_by": foreign.get("claimed_by"),
            "lease_expires_at": foreign.get("lease_expires_at"),
        }

    binding = notes.get("sandbox_binding")
    if isinstance(binding, Mapping) and binding.get("child_state") in realm.REALM_WAITING_STATES:
        return {
            "task_id": tid,
            "kind": "realm",
            "project": "realm",
            "foreign_state": binding.get("child_state"),
            "child_graph_id": binding.get("child_graph_id"),
        }

    bus = notes.get("bus_wait")
    if isinstance(bus, Mapping) and bus.get("item_id"):
        out: dict[str, Any] = {
            "task_id": tid,
            "kind": "bus",
            "project": bus.get("project") or "bus",
            "foreign_state": "pending",
            "item_id": bus.get("item_id"),
        }
        for key in ("fingerprint", "published", "due_at", "graph_id", "node_id"):
            if bus.get(key) is not None:
                out[key] = bus[key]
        created, sla = bus.get("created_s"), bus.get("sla_class")
        if isinstance(created, (int, float)) and not isinstance(created, bool) and isinstance(sla, str):
            out["burn_s"] = fsm_map.htil_burn(str(bus["item_id"]), sla, now_s, float(created))["burn_s"]
            out["sla_class"] = sla
        return out

    plane = notes.get("plane_wait")
    if isinstance(plane, Mapping) and plane.get("plane"):
        return {
            "task_id": tid,
            "kind": "plane",
            "project": "substrate",
            "foreign_state": plane.get("state"),
            "plane": plane.get("plane"),
        }

    return None


def explain_waiting(tasks: Iterable[Mapping[str, Any]], *, now_s: float) -> list[dict[str, Any]]:
    """Every waiting node's explanation, in task order."""
    out: list[dict[str, Any]] = []
    for task in tasks:
        if task.get("state") in _TERMINAL:
            continue
        got = explain_task(task, now_s=now_s)
        if got is not None:
            out.append(got)
    return out
