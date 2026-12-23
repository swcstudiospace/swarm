#!/usr/bin/env python3
"""Texas-side reconciliation for Swarm continuum graphs (Wave 4).

For every node under the given graph ids, compares three views of the
same truth:

  history  — transitions recorded in the node's persisted XState
             snapshot (continuum_snapshots.snapshot -> context.history)
  ledger   — rows in continuum_transitions (Databend, via bendsql)
  flow     — messages on JetStream stream CONTINUUM_MACHINES with
             subject continuum.machine.<node_id>

and the final state (snapshot state vs the ledger's last to_state).
Writes a JSON report; exit 0 only when history == ledger == flow and
final states agree for every node.

Run with a python that has nats-py:

    python3 swarm/continuum_reconcile.py <out.json> <graph> [<graph> ...]

The Databend password is read from ~/.continuum/databend-omega.pass
and the NATS token from /etc/omega-plane-nats/nats-server.conf; neither
is printed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOME = Path(os.environ["HOME"])
BENDSQL = os.environ.get("CONTINUUM_BENDSQL", "bendsql")
PASS_FILE = os.environ.get(
    "CONTINUUM_PASS_FILE", str(HOME / ".continuum/databend-omega.pass"))
DB = os.environ.get("CONTINUUM_LEDGER_DB", "kanbanos_bridge")
NATS_URL = os.environ.get("CONTINUUM_NATS_URL", "nats://127.0.0.1:4422")
NATS_CONF = os.environ.get(
    "CONTINUUM_NATS_CONF", "/etc/omega-plane-nats/nats-server.conf")


def sql_rows(query: str) -> list[list[str]]:
    pw = Path(PASS_FILE).read_text(encoding="utf-8").strip()
    dsn = f"databend://omega_prime:{pw}@127.0.0.1:18000/default?sslmode=disable"
    # The DSN carries the password, so it goes in the environment, not on the argv.
    out = subprocess.run(
        [BENDSQL, f"--query=SET ROLE omega_plane; USE {DB}; {query}"],
        capture_output=True, text=True, check=True,
        env={**os.environ, "BENDSQL_DSN": dsn}).stdout.strip()
    return [line.split("\t") for line in out.split("\n")] if out else []


def _lit(value: str) -> str:
    """A SQL string literal. Databend reads backslash escapes, so backslashes go first."""
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def _unquote(cell: str) -> str:
    if cell.startswith('"') and cell.endswith('"'):
        return cell[1:-1].replace('""', '"')
    return cell


def snapshot_history(node_id: str) -> tuple[int, str]:
    rows = sql_rows(
        f"SELECT state, snapshot FROM continuum_snapshots "
        f"WHERE node_id = {_lit(node_id)}")
    if not rows:
        return 0, ""
    state, raw = rows[0][0], _unquote("\t".join(rows[0][1:]))
    snap = json.loads(raw)
    return len(snap["context"]["history"]), state


def ledger(node_id: str) -> tuple[int, str]:
    rows = sql_rows(
        f"SELECT seq, to_state FROM continuum_transitions "
        f"WHERE node_id = {_lit(node_id)} ORDER BY seq")
    if not rows:
        return 0, ""
    return len(rows), rows[-1][1]


def states_match(snap_state: str, last_state: str) -> bool:
    """Final-state agreement. A node with zero transitions has snapshot
    state 'proposed' and no ledger row (last_state ''), which agree.
    A missing snapshot ('') never matches anything (F-10)."""
    if not snap_state:
        return False
    if snap_state == last_state:
        return True
    return not last_state and snap_state == "proposed"


_ALLOWED_TOOLS = {"swarm-phase-verifier", "swarm-task-gate-verdicts", "swarm-ruling"}
_ALLOWED_OUTCOMES = {"passed", "pass", "ok", "approved", "done", "ruling"}


def _sanitise(part: str) -> str:
    out = []
    for ch in str(part or ""):
        out.append(ch if (ch.isalnum() and ch.isascii()) else f"-{ord(ch):04x}-")
    return "".join(out) or "-0000-"


_TOOL_CALLERS = {"swarm-phase-verifier": "swarm-phase-verifier",
                 "swarm-task-gate-verdicts": "swarm-task-gate-verdicts",
                 "swarm-ruling": "swarm-ruling"}


def receipts_ok(node_id: str) -> bool:
    """Every LAND ref must resolve exactly as bridge resolveEvidence
    requires (F-8): tool bound to node kind, caller == tool, correlation
    bound to graph, and the per-tool 64-hex/detail rule. A ruling receipt
    never LANDs a swarm node."""
    graph = node_id.split("/")[0] if node_id else ""
    rows = sql_rows(
        f"SELECT DISTINCT evidence_ref FROM continuum_transitions "
        f"WHERE node_id = {_lit(node_id)} AND event = 'LAND'")
    for (ref,) in rows:
        if not ref or not ref.startswith("ledger://receipts/"):
            return False
        rid = ref[len("ledger://receipts/"):]
        found = sql_rows(
            f"SELECT tool, outcome, detail, caller, correlation_id FROM continuum_receipts "
            f"WHERE receipt_id = {_lit(rid)}")
        if not found:
            return False
        tool, outcome = found[0][0], found[0][1]
        detail = found[0][2] if len(found[0]) > 2 else ""
        caller = found[0][3] if len(found[0]) > 3 else ""
        correlation = found[0][4] if len(found[0]) > 4 else ""
        if tool not in _ALLOWED_TOOLS or outcome not in _ALLOWED_OUTCOMES:
            return False
        if graph.startswith("swarm-phases-") and tool != "swarm-phase-verifier":
            return False
        if graph.startswith("swarm-tasks-") and tool != "swarm-task-gate-verdicts":
            return False
        if (graph.startswith("swarm-phases-") or graph.startswith("swarm-tasks-")) and tool == "swarm-ruling":
            return False
        if _TOOL_CALLERS.get(tool) and caller != _TOOL_CALLERS[tool]:
            return False
        for prefix in ("swarm-phases-", "swarm-tasks-"):
            if graph.startswith(prefix) and _sanitise(correlation) != graph[len(prefix):]:
                return False
        if tool == "swarm-phase-verifier":
            dm = re.search(r"([0-9a-f]{64})", detail or "")
            if not dm or not rid.endswith(dm.group(1)[:32]):
                return False
        if tool == "swarm-task-gate-verdicts" and not re.search(r"[0-9a-f]{64}", detail or ""):
            return False
    return True


def _token() -> str:
    text = Path(NATS_CONF).read_text(encoding="utf-8")
    match = re.search(r"authorization\s*\{\s*token:\s*\"?([^\"\s}]+)\"?", text)
    if not match:
        raise RuntimeError(f"no authorization token found in {NATS_CONF}")
    return match.group(1)


async def flow_counts(graphs: list[str]) -> dict[str, int]:
    import nats

    nc = await nats.connect(NATS_URL, token=_token(),
                            max_reconnect_attempts=2, connect_timeout=10)
    try:
        js = nc.jetstream()
        info = await js.stream_info("CONTINUUM_MACHINES")
        counts: dict[str, int] = {}
        prefixes = tuple(f"continuum.machine.{g}/" for g in graphs)
        for seq in range(info.state.first_seq, info.state.last_seq + 1):
            try:
                msg = await js.get_msg("CONTINUUM_MACHINES", seq)
            except Exception:
                continue
            if msg.subject.startswith(prefixes):
                node_id = msg.subject[len("continuum.machine."):]
                counts[node_id] = counts.get(node_id, 0) + 1
        return counts
    finally:
        await nc.close()


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    out_path, graphs = argv[1], argv[2:]
    flow = asyncio.run(flow_counts(graphs))
    report: dict = {"graphs": {}, "totals": {}, "all_match": True}
    for graph in graphs:
        rows = sql_rows(
            f"SELECT node_id FROM continuum_snapshots "
            f"WHERE graph_id = {_lit(graph)} ORDER BY node_id")
        # Discover nodes from every view, not snapshots alone: a node
        # whose snapshot persist crashed after ledger/flow writes is
        # invisible to snapshot-only discovery yet must not reconcile.
        ledger_rows = sql_rows(
            f"SELECT DISTINCT node_id FROM continuum_transitions "
            f"WHERE graph_id = {_lit(graph)} ORDER BY node_id")
        node_ids = {r[0] for r in rows} | {r[0] for r in ledger_rows}
        node_ids |= {n for n in flow if n.startswith(f"{graph}/")}
        nodes = {}
        g_hist = g_led = g_flow = 0
        for node_id in sorted(node_ids):
            hist, snap_state = snapshot_history(node_id)
            led, last_state = ledger(node_id)
            fl = flow.get(node_id, 0)
            rcpts = receipts_ok(node_id)
            match = hist == led == fl and states_match(snap_state, last_state) and rcpts
            report["all_match"] = report["all_match"] and match
            nodes[node_id] = {
                "history": hist, "ledger": led, "flow": fl,
                "final_state_snapshot": snap_state,
                "final_state_ledger": last_state, "receipts_ok": rcpts,
                "match": match}
            g_hist += hist
            g_led += led
            g_flow += fl
        report["graphs"][graph] = {"nodes": nodes,
                                   "totals": {"history": g_hist,
                                              "ledger": g_led,
                                              "flow": g_flow}}
        report["totals"][graph] = {"history": g_hist, "ledger": g_led,
                                   "flow": g_flow}
    Path(out_path).write_text(json.dumps(report, indent=1),
                              encoding="utf-8")
    print(json.dumps({"totals": report["totals"],
                      "all_match": report["all_match"]}, indent=1))
    return 0 if report["all_match"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
