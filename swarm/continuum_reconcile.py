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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

def _operator_home() -> Path:
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        return Path(os.path.expanduser("~"))


# F-3: pinned — invoker env (CONTINUUM_BENDSQL/PASS_FILE/LEDGER_DB/
# NATS_URL/NATS_CONF/HOME) never selects executable, credentials, DB,
# or NATS endpoint for privileged reconciliation.
HOME = _operator_home()
_TRUSTED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# F-2 (Round 8): absolute executable from the trusted PATH only — a
# bare PATH-resolved name let a planted bendsql forge every view.
BENDSQL = shutil.which("bendsql", path=_TRUSTED_PATH) or "/usr/local/bin/bendsql"


def _sanitise_import_path() -> None:
    """F-2/F-5 (Round 8): drop PYTHONPATH-sourced sys.path entries and
    PYTHON* env before importing third-party modules (nats), so a
    planted nats.py shim never receives the NATS token."""
    _pp = {p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p}
    for _k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        os.environ.pop(_k, None)
    sys.path[:] = [p for p in sys.path if p and p not in _pp and p not in ("", ".")]
PASS_FILE = str(HOME / ".continuum/databend-omega.pass")
DB = "kanbanos_bridge"
if not re.fullmatch(r"[A-Za-z0-9_]+", DB):
    raise RuntimeError("invalid pinned ledger DB")
NATS_URL = "nats://127.0.0.1:4422"
NATS_CONF = "/etc/omega-plane-nats/nats-server.conf"


def sql_rows(query: str) -> list[list[str]]:
    pw = Path(PASS_FILE).read_text(encoding="utf-8").strip()
    dsn = f"databend://omega_prime:{pw}@127.0.0.1:18000/default?sslmode=disable"
    # The DSN carries the password, so it goes in the environment, not on the argv.
    # F-2 (Round 8): allowlist env — invoker PATH/LD_*/PYTHONPATH/
    # CONTINUUM_*/SWARM_* never reach bendsql.
    _env = {"PATH": _TRUSTED_PATH, "HOME": str(HOME)}
    for _k in ("LANG", "LC_ALL"):
        if os.environ.get(_k):
            _env[_k] = os.environ[_k]
    out = subprocess.run(
        [BENDSQL, f"--query=SET ROLE omega_plane; USE {DB}; {query}"],
        capture_output=True, text=True, check=True,
        env={**_env, "BENDSQL_DSN": dsn}).stdout.strip()
    if not out:
        return []
    # F-8: bendsql CSV-quotes fields containing tab/newline/quote;
    # parse quoted TSV (quoted fields may span lines, "" = literal ").
    import csv
    import io
    return list(csv.reader(io.StringIO(out), delimiter="\t",
                           quotechar='"', doublequote=True))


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


def _desanitise(part: str) -> str:
    return re.sub(r"-([0-9a-f]{4})-",
                  lambda m: chr(int(m.group(1), 16)), part or "")


def _delimited(text: str, needle: str) -> bool:
    if not needle:
        return False
    return bool(re.search(rf"(?:^|[^A-Za-z0-9._]){re.escape(needle)}(?![A-Za-z0-9._])",
                          text or ""))


def _parse_ts(v: str):
    from datetime import datetime, timezone
    try:
        return datetime.fromisoformat((v or "").replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def receipts_ok(node_id: str) -> bool:
    """Every LAND ref must resolve exactly as bridge resolveEvidence
    requires (F-8/F-1): tool bound to node kind, caller == tool,
    correlation AND phase/task subject bound to this node, and the
    per-tool digest rule (phase: id is exactly rcpt-swarm-<corr>-
    <subject>-<first32 of a digest cited in detail>; task: detail cites
    the subject and 64-hex envelope digests). Every approval
    evidence_ref (GATE_APPROVE/RESUME/REPROPOSE/ACTIVATE) must likewise
    resolve as a human/external ruling receipt bound to this node and
    minted at/after the gating transition it resolved. A ruling receipt
    never LANDs a swarm node."""
    graph = node_id.split("/")[0] if node_id else ""
    seg = node_id.split("/")[1] if "/" in node_id else ""
    subject_san = re.sub(r"^(phase|task)-", "", seg)
    subject_raw = _desanitise(subject_san)
    prefix = next((p for p in ("swarm-phases-", "swarm-tasks-")
                   if graph.startswith(p)), None)
    expected_prefix = f"rcpt-swarm-{graph[len(prefix):]}-{subject_san}-" if prefix else ""
    ledger_rows = sql_rows(
        f"SELECT seq, event, evidence_ref, at, to_state FROM continuum_transitions "
        f"WHERE node_id = {_lit(node_id)} ORDER BY seq")
    land_refs = {(r[2] if len(r) > 2 else "") for r in ledger_rows
                 if len(r) > 1 and r[1] == "LAND"}
    for ref in land_refs:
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
        if prefix:
            if _sanitise(correlation) != graph[len(prefix):]:
                return False
            if not subject_san or not rid.startswith(expected_prefix):
                return False
            if not (_delimited(detail, subject_raw) or _delimited(detail, subject_san)):
                return False
        if tool == "swarm-phase-verifier":
            digests = re.findall(r"[0-9a-f]{64}", detail or "")
            if not digests:
                return False
            if prefix and rid not in {expected_prefix + d[:32] for d in digests}:
                return False
            if not prefix and not any(rid.endswith(d[:32]) for d in digests):
                return False
            # F-5: repeat bridge template checks: exact adapter template
            # naming THIS subject and THIS correlation, id recomputed
            # from the template digest (not any cited 64-hex).
            tmpl = re.match(r"^swarm phase verifier digest ([0-9a-f]{64}) \(64-hex\); phase (.+?); correlation (.+?); verdict (\S+)(?:;.*)?$", detail or "")
            if not tmpl:
                return False
            if tmpl.group(2) not in (subject_raw, subject_san):
                return False
            if tmpl.group(3) != correlation:
                return False
            if prefix and rid != expected_prefix + tmpl.group(1)[:32]:
                return False
            # F-5: verdict word must be a LAND verdict; any debt content
            # (recorded-debt wording or an accepted_by= citation, under
            # any verdict word/formatting) needs accepted_by=user in the
            # normalised detail, exactly as _mirror_phase enforces.
            if tmpl.group(4) not in ("passed", "passed_with_recorded_debt"):
                return False
            _norm = re.sub(r"[\s\"']", "", detail or "").lower()
            if (tmpl.group(4) == "passed_with_recorded_debt"
                    or "recordeddebt" in _norm or "accepted_by=" in _norm):
                if "accepted_by=user" not in _norm:
                    return False
        if tool == "swarm-task-gate-verdicts":
            det = detail or ""
            if prefix:
                # F-5: repeat bridge episode binding: correlation token,
                # transition/verdicts_since/attempt/rework_loops, and
                # receipt-id recomputation from the cited digests.
                if not _delimited(det, correlation):
                    return False
                bind = re.search(r"transition ([^;]+); verdicts_since ([^;]+); attempt ([^;]+); rework_loops ([^;\s]+)", det)
                if not bind:
                    return False
                binding = (f"transition {bind.group(1)}; verdicts_since "
                           f"{bind.group(2)}; attempt {bind.group(3)}; "
                           f"rework_loops {bind.group(4)}")
                seed = None
                app = re.search(r"envelope digests: ([0-9a-f]{64}(?:, [0-9a-f]{64})*)", det)
                if det.startswith("signed gate verdict envelopes"):
                    if not app:
                        return False
                    seed = f"{','.join(app.group(1).split(', '))};{binding}"
                else:
                    done = re.search(r"verdict envelope digests: ([0-9a-f]{64}(?:, [0-9a-f]{64})*)", det)
                    if not done:
                        return False
                    res = re.search(r";\s*recorded result digest ([0-9a-f]{64})", det)
                    seed = (f"verdict envelope digests: {done.group(1)};"
                            f"{binding}" + (f";recorded result digest {res.group(1)}" if res else ""))
                short = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
                if rid != expected_prefix + short:
                    return False
            elif not re.search(r"[0-9a-f]{64}", det):
                return False
    # Approval evidence_refs: same binding as bridge resolveApprovalForNode.
    for idx, r in enumerate(ledger_rows):
        if len(r) < 3 or r[1] not in ("GATE_APPROVE", "RESUME", "REPROPOSE", "ACTIVATE"):
            continue
        ref = r[2]
        if not ref:
            # F-7: bare GATE_APPROVE/RESUME with no receipt fails closed
            # (REPROPOSE/ACTIVATE may legitimately carry no approval).
            if r[1] in ("GATE_APPROVE", "RESUME"):
                return False
            continue
        if not ref.startswith("ledger://receipts/"):
            return False
        rid = ref[len("ledger://receipts/"):]
        found = sql_rows(
            f"SELECT tool, outcome, detail, correlation_id, ts FROM continuum_receipts "
            f"WHERE receipt_id = {_lit(rid)}")
        if not found:
            return False
        a_tool, a_outcome = found[0][0], found[0][1]
        a_detail = found[0][2] if len(found[0]) > 2 else ""
        a_corr = found[0][3] if len(found[0]) > 3 else ""
        a_ts = found[0][4] if len(found[0]) > 4 else ""
        if a_tool not in ("human-approval", "external-ruling") \
                or a_outcome not in ("approved", "ruling", "ok"):
            return False
        if not prefix or _sanitise(a_corr) != graph[len(prefix):]:
            return False
        if not (subject_raw and (_delimited(a_detail, subject_raw)
                                 or _delimited(a_detail, subject_san)
                                 or _delimited(rid, subject_raw)
                                 or _delimited(rid, subject_san))):
            return False
        gating = ("GATE",) if r[1] == "GATE_APPROVE" else ("BLOCK", "HOLD", "GATE_REJECT")
        gate_at = ""
        gate_found = False
        for prior in reversed(ledger_rows[:idx]):
            if len(prior) > 1 and prior[1] in gating:
                gate_at = prior[3] if len(prior) > 3 else ""
                gate_found = True
                break
        # F-7: fail closed exactly like resolveApprovalForNode: when a
        # gating row exists, a missing receipt or gate timestamp (or an
        # unparseable one, or receipt before the gate) refuses.
        if gate_found:
            rt, gt = _parse_ts(a_ts), _parse_ts(gate_at)
            if not a_ts or not gate_at or rt is None or gt is None or rt < gt:
                return False
        # F-7: single-use across rows and nodes: the same approval ref
        # may appear in exactly one ledger row in the whole plane.
        global_rows = sql_rows(
            f"SELECT node_id, seq FROM continuum_transitions "
            f"WHERE evidence_ref = {_lit(ref)}")
        if len(global_rows) != 1:
            return False
    # F-4: when a canonical local store exists, kernel final state must
    # agree with the committed local row (absent store: legacy kernel-only
    # callers keep prior behaviour; main() below fails closed regardless).
    if _trusted_db().exists():
        _last = ledger_rows[-1][4] if ledger_rows and len(ledger_rows[-1]) > 4 else "proposed"
        if not local_episode_ok(node_id, _last or "proposed"):
            return False
    return True


_PHASE_KERNEL = {}
for _s in ("undiscussed", "not_run"):
    _PHASE_KERNEL[_s] = "proposed"
for _s in ("discussing", "discussed", "planning", "planned", "executing", "verification"):
    _PHASE_KERNEL[_s] = "active"
_PHASE_KERNEL.update({"human_needed": "gated", "passed": "landed",
                      "passed_with_recorded_debt": "landed"})
for _s in ("blocked_hold", "conflict_hold", "gaps_found", "failed", "held",
           "paused_user_choice", "done-hold"):
    _PHASE_KERNEL[_s] = "held"
_TASK_KERNEL = {"CREATED": "proposed", "VALIDATED": "proposed", "PLANNED": "proposed",
                "CLAIMED": "active", "IN_PROGRESS": "active", "IN_REVIEW": "active",
                "ESCALATED": "gated", "APPROVED": "landed", "DONE": "landed"}
for _s in ("CHANGES_REQUESTED", "BLOCKED", "FAILED", "RETRY", "CANCELLED"):
    _TASK_KERNEL[_s] = "held"


def _trusted_db() -> Path:
    """F-2/F-4: canonical local store — <repo>/.swarm/tasks.db only;
    SWARM_CONTINUUM_TRUSTED_STORE/SWARM_DIR env are never honoured, so
    reconciliation cannot be pointed at a planted DB."""
    return Path(__file__).resolve().parent.parent / ".swarm" / "tasks.db"


def local_episode_ok(node_id: str, kernel_state: str) -> bool:
    """F-4: kernel final state must agree with the committed local
    PhaseStateStore/TaskStore row (correlation + expected kernel state;
    landed phases need a valid verifier digest, debt-accepted when
    passed_with_recorded_debt, landed tasks a landed task state).
    Fail closed on missing store/row."""
    import sqlite3
    graph = node_id.split("/")[0] if node_id else ""
    seg = node_id.split("/")[1] if "/" in node_id else ""
    is_phase = graph.startswith("swarm-phases-")
    is_task = graph.startswith("swarm-tasks-")
    if not (is_phase or is_task):
        return True
    prefix = "swarm-phases-" if is_phase else "swarm-tasks-"
    subject = _desanitise(re.sub(r"^(phase|task)-", "", seg))
    db = _trusted_db()
    if not db.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            if is_phase:
                r = conn.execute("SELECT * FROM phase_state WHERE phase_id=?", (subject,)).fetchone()
                if r is None or _sanitise(r["correlation_id"]) != graph[len(prefix):]:
                    return False
                exp = _PHASE_KERNEL.get(r["stage"])
                if exp is None:
                    return False
                holds = json.loads(r["holds_json"] or "[]")
                if exp == "active" and holds:
                    exp = "held"
                if exp != kernel_state:
                    return False
                if kernel_state == "landed":
                    ev = json.loads(r["evidence_json"] or "{}")
                    if not re.match(r"^[0-9a-f]{64}$", str(ev.get("verifier_digest") or "")):
                        return False
                    if r["stage"] == "passed_with_recorded_debt":
                        debt = json.loads(r["debt_json"] or "[]")
                        if not debt or not all(isinstance(d, dict) and d.get("accepted_by") == "user" for d in debt):
                            return False
                return True
            r = conn.execute("SELECT * FROM tasks WHERE task_id=?", (subject,)).fetchone()
            if r is None or _sanitise(r["correlation_id"]) != graph[len(prefix):]:
                return False
            return _TASK_KERNEL.get(r["state"]) == kernel_state
        finally:
            conn.close()
    except Exception:
        return False


def _token() -> str:
    text = Path(NATS_CONF).read_text(encoding="utf-8")
    match = re.search(r"authorization\s*\{\s*token:\s*\"?([^\"\s}]+)\"?", text)
    if not match:
        raise RuntimeError(f"no authorization token found in {NATS_CONF}")
    return match.group(1)


async def flow_counts(graphs: list[str]) -> dict[str, int]:
    _sanitise_import_path()
    import nats
    if "site-packages" not in str(getattr(nats, "__file__", "")).replace(os.sep, "/"):
        raise RuntimeError("nats module resolved outside site-packages (refusing PYTHONPATH shim)")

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
            local_ok = local_episode_ok(node_id, snap_state)  # F-4: fail closed without canonical local row
            match = hist == led == fl and states_match(snap_state, last_state) and rcpts and local_ok
            report["all_match"] = report["all_match"] and match
            nodes[node_id] = {
                "history": hist, "ledger": led, "flow": fl,
                "final_state_snapshot": snap_state,
                "final_state_ledger": last_state, "receipts_ok": rcpts,
                "local_ok": local_ok, "match": match}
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
