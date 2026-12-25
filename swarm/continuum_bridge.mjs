/**
 * Continuum bridge for Swarm (agent-swarm) — Wave 4 adapter driver,
 * adapted from Core's Wave 3 bridge (gsd-pstack).
 *
 * Node bridge implementing the kernel driver discipline (SPEC §6)
 * for the C1 runner FSM, mirroring the reference driver
 * (kernel/driver/continuum.mjs) artefact-for-artefact:
 *   (1) send the event to the node's XState actor;
 *   (2) if history did not grow -> refusal, recorded locally, never mirrored;
 *   (3) for LAND, resolve the evidence ref BEFORE touching the actor;
 *   (4) insert one row into continuum_transitions (seq = history length);
 *   (5) publish the transition JSON to JetStream subject
 *       continuum.machine.<node_id> on stream CONTINUUM_MACHINES;
 *   (6) persist the snapshot (REPLACE INTO continuum_snapshots).
 *
 * Modes:
 *   ensure-schema                          apply continuum_schema.sql (idempotent)
 *   seed-receipt <id> <tool> <outcome> <detail> [correlation]
 *   create <node_id> <title> <owner>       register graph + node at proposed (idempotent)
 *   step <node_id> <title> <owner> <event-json-file>
 *                                          one transition; on refusal prints
 *                                          {"refused":true,"why":...} and exits 3;
 *                                          on success prints {"state","history","record"}
 *   state <node_id>                        current snapshot summary or {"exists":false}
 *   board <prefix>                         held + gated nodes under the prefix
 *
 * Plane parameters come from the environment, with Texas defaults:
 *   CONTINUUM_BENDSQL        (bendsql, from PATH)
 *   CONTINUUM_PASS_FILE      (~/.continuum/databend-omega.pass) — read at
 *                            runtime, never printed or logged
 *   CONTINUUM_PYTHON         (python3; needs nats-py)
 *   CONTINUUM_PUBLISH_PY     (sibling continuum_publish.py)
 *   CONTINUUM_NATS_URL       (nats://127.0.0.1:4422, used by the publisher)
 *   CONTINUUM_NATS_CONF      (/etc/omega-plane-nats/nats-server.conf)
 *   CONTINUUM_LEDGER_DB      (kanbanos_bridge)
 */
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createActor } from 'xstate';
import { phaseStateMachine, PHASE_MACHINE_VERSION } from './continuum/phase-state.machine.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const HOME = process.env.HOME;
const KERNEL_VERSION = '1.0.0';

const BENDSQL = process.env.CONTINUUM_BENDSQL || 'bendsql';
const PASS_FILE = process.env.CONTINUUM_PASS_FILE || `${HOME}/.continuum/databend-omega.pass`;
const PW = readFileSync(PASS_FILE, 'utf8').trim();
const CONNECTION = ['--host', '127.0.0.1', '--port', '18000', '--user', 'omega_prime', '--database', 'default', '--tls', 'false'];
const DB = process.env.CONTINUUM_LEDGER_DB || 'kanbanos_bridge';
// Interpolated as an identifier into every query, so nothing but a bare name is accepted.
if (!/^\w+$/.test(DB)) throw new Error('invalid CONTINUUM_LEDGER_DB');
const PY = process.env.CONTINUUM_PYTHON || 'python3';
const PUBLISH = process.env.CONTINUUM_PUBLISH_PY || `${HERE}/continuum_publish.py`;

// The password goes in the environment (an argv is readable by every local user), and in its own variable so no
// character of it has to survive URL parsing. A DSN inherited from the caller would override the flags.
const BENDSQL_ENV = { ...process.env, BENDSQL_PASSWORD: PW };
delete BENDSQL_ENV.BENDSQL_DSN;
function sql(q) {
  return execFileSync(BENDSQL, [...CONNECTION, `--query=SET ROLE omega_plane; USE ${DB}; ${q}`], {
    encoding: 'utf8',
    env: BENDSQL_ENV,
  });
}
function sqlRows(q) {
  const out = sql(q).trim();
  return out ? out.split('\n').map((l) => l.split('\t')) : [];
}
function publish(subject, obj, msgId) {
  const dir = mkdtempSync(join(tmpdir(), 'swarm-continuum-pub-'));
  try {
    const f = join(dir, 'payload.json');
    writeFileSync(f, JSON.stringify(obj));
    return execFileSync(PY, [PUBLISH, subject, f, msgId], { encoding: 'utf8', env: { ...process.env } }).trim();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
// A SQL string literal. Databend reads backslash escapes inside literals, so backslashes are escaped before quotes.
const lit = (s) => `'${String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "''").replaceAll('\0', '\\0')}'`;
const now = () => new Date().toISOString();
const graphOf = (nodeId) => nodeId.split('/')[0];

function validateNodeId(nodeId) {
  if (!nodeId || /[\s.]/.test(nodeId) || !nodeId.includes('/')) {
    throw new Error(`invalid node_id '${nodeId}': must be '<graph>/<node>' with no dots or whitespace`);
  }
}

// ---- mirror machinery (SPEC §6, as the reference driver) ----
function mirrorTransition(actor, nodeId, ev) {
  const before = actor.getSnapshot().context.history.length;
  // The ledger is append-only. A snapshot behind it (its save failed, or it was lost) may only be caught up by the
  // retry of that very step, which keeps the row already written and its timestamp.
  const [newest] = sqlRows(`SELECT seq, event, at FROM continuum_transitions WHERE node_id = ${lit(nodeId)} ORDER BY seq DESC LIMIT 1`);
  const retry = Boolean(newest) && Number(newest[0]) === before + 1 && newest[1] === ev.type;
  if (newest && Number(newest[0]) > before && !retry) {
    throw new Error(`ledger of ${nodeId} is ahead of its snapshot (seq ${newest[0]}, snapshot ${before})`);
  }
  actor.send(retry ? { ...ev, at: newest[2] } : ev);
  const h = actor.getSnapshot().context.history;
  if (h.length === before) return null;
  // A resume carries the ruling receipt in its note; the machine does not copy it, so it is added here.
  const last = h[h.length - 1];
  const rec = last.note === undefined && ev.note ? { ...last, note: ev.note } : last;
  const origin = rec.origin ?? '';
  const evidenceRef = rec.event === 'LAND' ? (ev.evidenceRef ?? '') : '';
  if (!retry) sql(`INSERT INTO continuum_transitions (node_id, graph_id, seq, from_state, to_state, event, origin_state, evidence_ref, at, note) VALUES (${lit(nodeId)}, ${lit(graphOf(nodeId))}, ${h.length}, ${lit(rec.from)}, ${lit(rec.to)}, ${lit(rec.event)}, ${origin ? lit(origin) : 'NULL'}, ${evidenceRef ? lit(evidenceRef) : 'NULL'}, ${lit(rec.at)}, ${lit(rec.note ?? '')})`);
  publish(`continuum.machine.${nodeId}`, { node_id: nodeId, seq: h.length, ...rec }, `${nodeId}:${h.length}`);
  return rec;
}
function persistSnapshot(actor, nodeId) {
  const snap = actor.getSnapshot();
  const ctx = snap.context;
  // One statement, so a failure can never leave the node without its snapshot (which would restart its history).
  sql(`REPLACE INTO continuum_snapshots (node_id, graph_id, state, gate_question, hold_reason, hold_origin, snapshot, kernel_version, saved_at) ON (node_id) VALUES (${lit(nodeId)}, ${lit(graphOf(nodeId))}, ${lit(snap.value)}, ${lit(ctx.gateQuestion)}, ${lit(ctx.holdReason)}, ${lit(ctx.holdOrigin)}, ${lit(JSON.stringify(actor.getPersistedSnapshot()))}, ${lit(`${KERNEL_VERSION}/${PHASE_MACHINE_VERSION}`)}, ${lit(now())})`);
}
function snapshotRow(nodeId) {
  const rows = sqlRows(`SELECT snapshot FROM continuum_snapshots WHERE node_id = ${lit(nodeId)}`);
  return rows.length ? rows[0] : null;
}
function restoreActor(nodeId) {
  const row = snapshotRow(nodeId);
  if (!row) return null;
  let raw = row.join('\t');
  if (raw.startsWith('"')) raw = raw.slice(1, -1).replaceAll('""', '"'); // bendsql CSV-quoting (DF-064)
  return createActor(phaseStateMachine, { snapshot: JSON.parse(raw) }).start();
}
// Guard §4.1: a LAND ref must resolve to a real continuum_receipts row.
function resolveEvidence(ref) {
  if (!ref) return null;
  const m = /^ledger:\/\/receipts\/(.+)$/.exec(ref);
  if (!m) return null;
  const rows = sqlRows(`SELECT receipt_id FROM continuum_receipts WHERE receipt_id = ${lit(m[1])}`);
  return rows.length ? rows[0][0] : null;
}
function seedReceipt(receiptId, tool, outcome, detail, correlation = '') {
  sql(`DELETE FROM continuum_receipts WHERE receipt_id = ${lit(receiptId)}`);
  sql(`INSERT INTO continuum_receipts (receipt_id, ts, correlation_id, caller, tool, outcome, detail) VALUES (${lit(receiptId)}, ${lit(now())}, ${lit(correlation)}, 'swarm-continuum-adapter', ${lit(tool)}, ${lit(outcome)}, ${lit(detail)})`);
}
function ensureGraph(graphId, title, owner) {
  const existing = sqlRows(`SELECT graph_id FROM continuum_graphs WHERE graph_id = ${lit(graphId)}`);
  if (!existing.length) {
    sql(`INSERT INTO continuum_graphs (graph_id, title, owner, kernel_version, machine_version, created_at) VALUES (${lit(graphId)}, ${lit(title)}, ${lit(owner)}, ${lit(KERNEL_VERSION)}, ${lit(PHASE_MACHINE_VERSION)}, ${lit(now())})`);
  }
}

const mode = process.argv[2];
const out = { mode, kernel: KERNEL_VERSION, phase_machine: PHASE_MACHINE_VERSION, results: [] };

if (mode === 'ensure-schema') {
  const raw = readFileSync(`${HERE}/continuum_schema.sql`, 'utf8');
  const stmts = raw.split('\n').filter((l) => !l.trim().startsWith('--')).join('\n').split(/;\s*\n/).map((s) => s.trim()).filter((s) => s.startsWith('CREATE TABLE'));
  for (const s of stmts) sql(s);
  const tables = sqlRows(`SHOW TABLES`).map((r) => r[0]).filter((t) => t.startsWith('continuum_'));
  out.results.push({ applied: stmts.length, continuum_tables: tables });
  console.log(JSON.stringify(out, null, 1));
} else if (mode === 'seed-receipt') {
  const [, , , id, tool, outcome, detail, correlation] = process.argv;
  seedReceipt(id, tool, outcome, detail, correlation ?? '');
  out.results.push({ receipt: id, resolves: Boolean(resolveEvidence(`ledger://receipts/${id}`)) });
  console.log(JSON.stringify(out, null, 1));
} else if (mode === 'create') {
  const [, , , nodeId, title, owner] = process.argv;
  validateNodeId(nodeId);
  ensureGraph(graphOf(nodeId), title ?? nodeId, owner ?? '');
  const existing = restoreActor(nodeId);
  if (existing) {
    console.log(JSON.stringify({ node_id: nodeId, state: String(existing.getSnapshot().value), history: existing.getSnapshot().context.history.length, created: false }));
  } else {
    const actor = createActor(phaseStateMachine, { input: { nodeId, title: title ?? nodeId, owner: owner ?? '' } }).start();
    persistSnapshot(actor, nodeId);
    console.log(JSON.stringify({ node_id: nodeId, state: String(actor.getSnapshot().value), history: 0, created: true }));
  }
} else if (mode === 'step') {
  const [, , , nodeId, title, owner, eventFile] = process.argv;
  validateNodeId(nodeId);
  ensureGraph(graphOf(nodeId), title ?? nodeId, owner ?? '');
  const ev = { ...JSON.parse(readFileSync(eventFile, 'utf8')) };
  ev.at = ev.at ?? now();
  // Guard §4.1 / discipline step (3): LAND resolves evidence BEFORE the actor.
  if (ev.type === 'LAND' && !resolveEvidence(ev.evidenceRef)) {
    console.log(JSON.stringify({ refused: true, why: `evidence ref does not resolve: ${ev.evidenceRef ?? '(empty)'}` }));
    process.exit(3);
  }
  const actor = restoreActor(nodeId)
    ?? createActor(phaseStateMachine, { input: { nodeId, title: title ?? nodeId, owner: owner ?? '' } }).start();
  const stateBefore = String(actor.getSnapshot().value);
  const rec = mirrorTransition(actor, nodeId, ev);
  if (!rec) {
    console.log(JSON.stringify({ refused: true, why: `machine refused ${ev.type} in state ${stateBefore} (illegal transition or empty-evidence guard)` }));
    process.exit(3);
  }
  persistSnapshot(actor, nodeId);
  console.log(JSON.stringify({ state: String(actor.getSnapshot().value), history: actor.getSnapshot().context.history.length, record: rec }));
} else if (mode === 'state') {
  const nodeId = process.argv[3];
  const rows = sqlRows(`SELECT state, gate_question, hold_reason, hold_origin, kernel_version, saved_at FROM continuum_snapshots WHERE node_id = ${lit(nodeId)}`);
  if (!rows.length) {
    console.log(JSON.stringify({ exists: false, node_id: nodeId }));
  } else {
    const [state, gate_question, hold_reason, hold_origin, kernel_version, saved_at] = rows[0];
    const count = Number(sqlRows(`SELECT count() FROM continuum_transitions WHERE node_id = ${lit(nodeId)}`)[0][0]);
    console.log(JSON.stringify({ exists: true, node_id: nodeId, state, gate_question, hold_reason, hold_origin, kernel_version, saved_at, transitions: count }));
  }
} else if (mode === 'board') {
  const prefix = process.argv[3] ?? '';
  const board = sqlRows(`SELECT node_id, state, gate_question, hold_reason, hold_origin FROM continuum_snapshots WHERE node_id LIKE ${lit(`${prefix}%`)} AND state IN ('held', 'gated') ORDER BY node_id`);
  out.results = board.map(([node_id, state, gate_question, hold_reason, hold_origin]) => ({ node_id, state, gate_question, hold_reason, hold_origin }));
  console.log(JSON.stringify(out, null, 1));
} else {
  throw new Error(`unknown mode ${mode}`);
}
