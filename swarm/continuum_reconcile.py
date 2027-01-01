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
from collections import Counter
from pathlib import Path
from typing import Any

HOME = Path(os.environ["HOME"])
BENDSQL = os.environ.get("CONTINUUM_BENDSQL", "bendsql")
PASS_FILE = os.environ.get(
    "CONTINUUM_PASS_FILE", str(HOME / ".continuum/databend-omega.pass"))
DB = os.environ.get("CONTINUUM_LEDGER_DB", "kanbanos_bridge")
NATS_URL = os.environ.get("CONTINUUM_NATS_URL", "nats://127.0.0.1:4422")
NATS_CONF = os.environ.get(
    "CONTINUUM_NATS_CONF", "/etc/omega-plane-nats/nats-server.conf")


def sql_rows(query: str) -> list[list[str]]:
    if not re.fullmatch(r"\w+", DB):  # interpolated as an identifier
        raise ValueError("invalid CONTINUUM_LEDGER_DB")
    pw = Path(PASS_FILE).read_text(encoding="utf-8").strip()
    # The password goes in the environment, not on the argv, and not through a URL; an inherited DSN would override.
    env = {k: v for k, v in os.environ.items() if k != "BENDSQL_DSN"}
    env["BENDSQL_PASSWORD"] = pw
    out = subprocess.run(
        [BENDSQL, "--host", "127.0.0.1", "--port", "18000", "--user", "omega_prime",
         "--database", "default", "--tls", "false", f"--query=SET ROLE omega_plane; USE {DB}; {query}"],
        capture_output=True, text=True, check=True, env=env).stdout.strip()
    return [line.split("\t") for line in out.split("\n")] if out else []


def _lit(value: str) -> str:
    """A SQL string literal. Databend reads backslash escapes, so backslashes go first."""
    return "'" + value.replace("\\", "\\\\").replace("'", "''").replace("\0", "\\0") + "'"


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
        prefixes = tuple(f"continuum.machine.{g}/" for g in graphs)

        async def subject(seq: int) -> str | None:
            try:
                message = await js.get_msg("CONTINUUM_MACHINES", seq)
            except Exception:
                return None
            return str(message.subject)

        # awaited one at a time, in sequence order
        subjects = [await subject(seq) for seq in range(info.state.first_seq, info.state.last_seq + 1)]
        return dict(Counter(s.removeprefix("continuum.machine.") for s in subjects if s and s.startswith(prefixes)))
    finally:
        await nc.close()


def _node_report(node_id: str, flow_count: int) -> dict[str, Any]:
    hist, snap_state = snapshot_history(node_id)
    led, last_state = ledger(node_id)
    # A node with no transition yet is still where create put it.
    match = hist == led == flow_count and snap_state == (last_state if hist else "proposed")
    return {
        "history": hist, "ledger": led, "flow": flow_count,
        "final_state_snapshot": snap_state,
        "final_state_ledger": last_state, "match": match}


def _graph_report(graph: str, flow: dict[str, int]) -> dict[str, Any]:
    # A node missing from one view is exactly what must be reported, so all three are inventoried.
    rows = sql_rows(
        f"SELECT node_id FROM continuum_snapshots WHERE graph_id = {_lit(graph)} "
        f"UNION SELECT node_id FROM continuum_transitions WHERE graph_id = {_lit(graph)}")
    node_ids = {row[0] for row in rows} | {n for n in flow if n.startswith(f"{graph}/")}
    nodes = {node_id: _node_report(node_id, flow.get(node_id, 0)) for node_id in sorted(node_ids)}
    totals = {view: sum(node[view] for node in nodes.values()) for view in ("history", "ledger", "flow")}
    return {"nodes": nodes, "totals": totals}


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    out_path, graphs = argv[1], argv[2:]
    flow = asyncio.run(flow_counts(graphs))
    sections = {graph: _graph_report(graph, flow) for graph in graphs}
    report: dict[str, Any] = {
        "graphs": sections,
        "totals": {graph: section["totals"] for graph, section in sections.items()},
        "all_match": all(node["match"] for section in sections.values() for node in section["nodes"].values()),
    }
    Path(out_path).write_text(json.dumps(report, indent=1),
                              encoding="utf-8")
    print(json.dumps({"totals": report["totals"],
                      "all_match": report["all_match"]}, indent=1))
    return 0 if report["all_match"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
