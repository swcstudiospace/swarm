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
 *   (6) persist the snapshot (DELETE + INSERT into continuum_snapshots).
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
import { createHash } from 'node:crypto';
import { userInfo } from 'node:os';
import { accessSync, constants, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
// F-10/F-1: xstate (and the machine importing it) load lazily/tolerantly
// so read-only modes (state/receipt/board) still answer fail-closed
// degraded results when the optional install is absent; write modes
// that need an actor fail with a clear error instead of an import crash.
// Token handling: capture the caller token, then strip both token names
// from this process's environment so no child (bendsql/python publisher)
// or /proc/<pid>/environ reader inherits the shared secret.
// F-1/F-2: expected secrets are read ONLY from operator-owned token
// files pinned to the passwd home (~/.continuum/*.token), never from
// invoker-supplied environment (CONTINUUM_SECRETS_DIR, *_TOKEN_FILE and
// HOME are all ignored for expected locations). A direct invoker can
// set every env pair to equal strings; it cannot place expected files
// in the operator's home unless it already holds those credentials.
// Caller presentation still arrives via CONTINUUM_BRIDGE_CALLER_* env.
function readSecretFile(p) { try { return readFileSync(p, 'utf8').trim(); } catch { return ''; } }
const OPERATOR_HOME = (() => { try { return userInfo().homedir || ''; } catch { return ''; } })();
const SECRETS_DIR = OPERATOR_HOME ? `${OPERATOR_HOME}/.continuum` : '';
const BRIDGE_TOKEN = readSecretFile(`${SECRETS_DIR}/bridge.token`);
const CALLER_TOKEN = process.env.CONTINUUM_BRIDGE_CALLER_TOKEN;
// Per-tool seed tokens, likewise file-backed expected secrets.
const TOOL_SEED_TOKENS = {
  'swarm-phase-verifier': readSecretFile(`${SECRETS_DIR}/phase-verifier.token`),
  'swarm-task-gate-verdicts': readSecretFile(`${SECRETS_DIR}/task-verdict.token`),
  'swarm-ruling': readSecretFile(`${SECRETS_DIR}/ruling.token`),
};
const TOOL_CALLER_TOKENS = {
  'swarm-phase-verifier': process.env.CONTINUUM_BRIDGE_CALLER_PHASE_VERIFIER_TOKEN,
  'swarm-task-gate-verdicts': process.env.CONTINUUM_BRIDGE_CALLER_TASK_VERDICT_TOKEN,
  'swarm-ruling': process.env.CONTINUUM_BRIDGE_CALLER_RULING_TOKEN,
};
const CALLER_OWNER_TOKEN = process.env.CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN;
// Authenticated caller identity recorded per tool (never one generic
// caller for every tool, so a forged receipt is attributable).
const TOOL_CALLERS = {
  'swarm-phase-verifier': 'swarm-phase-verifier',
  'swarm-task-gate-verdicts': 'swarm-task-gate-verdicts',
  'swarm-ruling': 'swarm-ruling',
};
const TOKEN_ENV_NAMES = [
  'CONTINUUM_BRIDGE_TOKEN', 'CONTINUUM_BRIDGE_CALLER_TOKEN',
  'CONTINUUM_PHASE_VERIFIER_TOKEN', 'CONTINUUM_TASK_VERDICT_TOKEN',
  'CONTINUUM_RULING_TOKEN',
  'CONTINUUM_BRIDGE_CALLER_PHASE_VERIFIER_TOKEN',
  'CONTINUUM_BRIDGE_CALLER_TASK_VERDICT_TOKEN',
  'CONTINUUM_BRIDGE_CALLER_RULING_TOKEN',
  'CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN',
];
for (const name of TOKEN_ENV_NAMES) delete process.env[name];
// F-1 (Round 8): loader/interpreter hijack vectors never propagate
// from this privileged process to any child, whatever the invoker set.
for (const name of Object.keys(process.env)) {
  if (/^(LD_|DYLD_)/.test(name) || ['NODE_OPTIONS', 'NODE_PATH', 'PYTHONPATH', 'PYTHONHOME', 'PYTHONSTARTUP', 'BENDSQL_DSN'].includes(name)) delete process.env[name];
}
const TRUSTED_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin';
function resolveTrustedExecutable(name) {
  for (const dir of TRUSTED_PATH.split(':')) {
    const p = `${dir}/${name}`;
    try { accessSync(p, constants.X_OK); return p; } catch { /* keep looking */ }
  }
  return `/usr/local/bin/${name}`; // absolute fail-closed fallback, never PATH-resolved
}
let createActor = null;
let phaseStateMachine = null;
let PHASE_MACHINE_VERSION = '1.1.0';
let XSTATE_ERROR = '';
try {
  // F-4: vendored machine only — no third-party (xstate) code loads in
  // this privileged process (tokens, Databend password, JetStream).
  ({ createActor, phaseStateMachine, PHASE_MACHINE_VERSION } = await import('./continuum/phase-state.machine.mjs'));
} catch (e) {
  XSTATE_ERROR = `phase machine unavailable: ${e?.message ?? e}`;
}
function assertMachine() {
  if (!createActor || !phaseStateMachine) throw new Error(XSTATE_ERROR || 'phase machine unavailable');
}
// F-6: swarm nodes require a per-owner credential, not merely the
// generic bridge caller token. Owner must match the graph kind and
// present the owner token file's secret via CALLER_OWNER_TOKEN.
function swarmOwnerOk(nodeId, owner) {
  const g = graphOf(nodeId ?? '');
  let expectedOwner = null;
  if (g.startsWith('swarm-phases-')) expectedOwner = 'swarm-phase-store';
  else if (g.startsWith('swarm-tasks-')) expectedOwner = 'swarm-taskstore';
  else return true;
  if (owner !== expectedOwner) return false;
  const expected = readSecretFile(`${SECRETS_DIR}/owner-${owner}.token`);
  return Boolean(expected) && CALLER_OWNER_TOKEN === expected;
}
const PINNED_ENV_NAMES = [
  'CONTINUUM_BENDSQL', 'CONTINUUM_PYTHON', 'CONTINUUM_PUBLISH_PY',
  'CONTINUUM_PASS_FILE', 'CONTINUUM_NATS_TOKEN_FILE', 'CONTINUUM_NATS_CONF',
  'CONTINUUM_NATS_URL', 'CONTINUUM_LEDGER_DB', 'CONTINUUM_SECRETS_DIR',
  'CONTINUUM_BRIDGE_TEST_SECRETS', 'SWARM_CONTINUUM_TRUSTED_STORE',
];
function childEnv(extra = {}) {
  // F-1 (Round 8): allowlist by construction — PATH (trusted, fixed),
  // HOME (passwd home) and locale only, plus caller-supplied extras
  // (BENDSQL_DSN). Invoker PATH/LD_*/NODE_OPTIONS/PYTHONPATH/SWARM_DIR/
  // CONTINUUM_*/token names can never reach bendsql/python children.
  const env = { PATH: TRUSTED_PATH };
  if (OPERATOR_HOME) env.HOME = OPERATOR_HOME;
  if (process.env.LANG) env.LANG = process.env.LANG;
  if (process.env.LC_ALL) env.LC_ALL = process.env.LC_ALL;
  return { ...env, ...extra };
}
const LOCAL_CHECK = `${dirname(fileURLToPath(import.meta.url))}/continuum_local_check.py`;
// F-1: direct step must also bind to the committed local episode —
// receipt self-consistency alone never lands/approves a swarm node.
function localEpisodeOk(nodeId, ev) {
  const g = graphOf(nodeId ?? '');
  if (!g.startsWith('swarm-phases-') && !g.startsWith('swarm-tasks-')) return true;
  const ref = ev.evidenceRef ?? ev.approvalRef ?? '';
  try {
    const out = execFileSync(PY, ['-I', LOCAL_CHECK, nodeId, ev.type ?? '', ref], { encoding: 'utf8', env: childEnv() });
    return JSON.parse(out.trim()).ok === true;
  } catch { return false; }
}

const HERE = dirname(fileURLToPath(import.meta.url));
const HOME = process.env.HOME;
const KERNEL_VERSION = '1.0.0';

// F-1: pin executables/credential paths; invoker env never selects them.
const BENDSQL = resolveTrustedExecutable('bendsql');
const PASS_FILE = `${OPERATOR_HOME}/.continuum/databend-omega.pass`;
const PW = readSecretFile(PASS_FILE);
const DSN = `databend://omega_prime:${PW}@127.0.0.1:18000/default?sslmode=disable`;
const DB = 'kanbanos_bridge';
const PY = resolveTrustedExecutable('python3');
const PUBLISH = `${HERE}/continuum_publish.py`;

// The DSN carries the password, so it goes in the environment: an argv is readable by every local user.
function sql(q) {
  return execFileSync(BENDSQL, [`--query=SET ROLE omega_plane; USE ${DB}; ${q}`], {
    encoding: 'utf8',
    env: childEnv({ BENDSQL_DSN: DSN }),
  });
}
// F-8: bendsql CSV-quotes fields containing tab/newline/quote (the
// same quoting restoreActor special-cased for snapshot JSON): a quoted
// field may span lines and "" is a literal quote. Parse properly
// instead of naively splitting on newline then tab.
function parseTsvRows(text) {
  const rows = [];
  let row = [], field = '', inQ = false, fieldStart = true;
  const pushField = () => { row.push(field); field = ''; fieldStart = true; };
  const pushRow = () => { pushField(); rows.push(row); row = []; };
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inQ) {
      if (ch === '"') {
        if (text[i + 1] === '"') { field += '"'; i++; }
        else inQ = false;
      } else field += ch;
    } else if (ch === '"' && fieldStart) { inQ = true; fieldStart = false; }
    else if (ch === '\t') pushField();
    else if (ch === '\n') pushRow();
    else if (ch === '\r') { /* strip CR of CRLF */ }
    else { field += ch; fieldStart = false; }
  }
  if (field.length || row.length) pushRow();
  return rows;
}
function sqlRows(q) {
  const out = sql(q);
  return out.trim() ? parseTsvRows(out.replace(/\n$/, '')) : [];
}
function publish(subject, obj, msgId) {
  const dir = mkdtempSync(join(tmpdir(), 'swarm-continuum-pub-'));
  try {
    const f = join(dir, 'payload.json');
    writeFileSync(f, JSON.stringify(obj));
    const args = [PUBLISH, subject, f];
    if (msgId) args.push(msgId); // JetStream dedup id: republishing a seq is a no-op
    return execFileSync(PY, ['-I', ...args], { encoding: 'utf8', env: childEnv() }).trim();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
// A SQL string literal. Databend reads backslash escapes inside literals, so backslashes are escaped before quotes.
const lit = (s) => `'${String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "''")}'`;
const now = () => new Date().toISOString();
const graphOf = (nodeId) => nodeId.split('/')[0];

const SEGMENT_RE = /^[A-Za-z0-9_-]+$/;
function validateNodeId(nodeId) {
  // Allowlist per segment (F-9): alphanumerics, '_' and '-' only -- no dots,
  // whitespace, '/', NATS wildcards ('*', '>', '?'), SQL/LIKE metachars.
  const parts = String(nodeId ?? '').split('/');
  if (parts.length !== 2 || !SEGMENT_RE.test(parts[0]) || !SEGMENT_RE.test(parts[1])) {
    throw new Error(`invalid node_id '${nodeId}': must be exactly '<graph>/<node>' with [A-Za-z0-9_-] segments`);
  }
}
function validatePrefix(prefix) {
  if (!/^[A-Za-z0-9_/-]*$/.test(prefix ?? '')) {
    throw new Error(`invalid board prefix '${prefix}': only [A-Za-z0-9_/-] allowed`);
  }
}
const likeEscape = (s) => String(s).replace(/\\/g, '\\\\').replace(/%/g, '\\%').replace(/_/g, '\\_');
function assertCallerToken() {
  // F-7: write modes fail closed. CONTINUUM_BRIDGE_TOKEN must be
  // configured and the caller must present it (adapter forwards it via
  // env, never argv); without a configured token any local invoker
  // could seed receipts and step GATE_APPROVE/RESUME/LAND.
  const expected = BRIDGE_TOKEN;
  if (!expected) {
    throw new Error('bridge caller not authorised: CONTINUUM_BRIDGE_TOKEN not configured (fail closed)');
  }
  if (CALLER_TOKEN !== expected) {
    throw new Error('bridge caller not authorised: missing/invalid CONTINUUM_BRIDGE_CALLER_TOKEN');
  }
}
const RECEIPT_TOOLS = new Set(['swarm-phase-verifier', 'swarm-task-gate-verdicts', 'swarm-ruling']);
const RECEIPT_OUTCOMES = new Set(['passed', 'pass', 'ok', 'approved', 'done', 'ruling']);
// F-2: approval evidence must be a pre-existing human/external ruling
// receipt. Adapter-seeded verifier/ruling receipts never count as
// human approval, however well-formed.
const APPROVAL_TOOLS = new Set(['human-approval', 'external-ruling']);
const APPROVAL_OUTCOMES = new Set(['approved', 'ruling', 'ok']);
const RECEIPT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{2,127}$/;
function validateReceiptId(id) {
  // F-8: only well-shaped receipt ids may be seeded/resolved; arbitrary
  // caller ids cannot collide with the adapter's rcpt-swarm- namespace.
  if (!RECEIPT_ID_RE.test(String(id ?? ''))) {
    throw new Error(`invalid receipt_id '${id}': must match ${RECEIPT_ID_RE}`);
  }
}

// ---- mirror machinery (SPEC §6, as the reference driver) ----
// Idempotency: ledger insert is skipped when the seq row already exists,
// flow publishes carry a per-seq JetStream dedup id, and step mode first
// reconciles snapshot vs ledger (replaying ledger rows the snapshot has
// not yet persisted, or completing ledger rows for a snapshot ahead of
// the ledger) so a crash between insert/publish/persist replays cleanly.
function ledgerRows(nodeId) {
  return sqlRows(`SELECT seq, from_state, to_state, event, evidence_ref, at, note, origin_state FROM continuum_transitions WHERE node_id = ${lit(nodeId)} ORDER BY seq`).map(([seq, from_state, to_state, event, evidence_ref, at, note, origin_state]) => ({ seq: Number(seq), from_state, to_state, event, evidence_ref: evidence_ref ?? '', at: at ?? '', note: note ?? '', origin_state: origin_state ?? '' }));
}
function eventFromLedgerRow(row) {
  const ev = { type: row.event, at: row.at };
  if (row.event === 'GATE') ev.question = row.note;
  else if (row.event === 'GATE_REJECT' || row.event === 'HOLD' || row.event === 'BLOCK') ev.reason = row.note;
  else if (row.event === 'LAND') ev.evidenceRef = row.evidence_ref;
  else if (row.event === 'GATE_APPROVE' || row.event === 'RESUME' || row.event === 'REPROPOSE' || row.event === 'ACTIVATE') {
    if (row.evidence_ref) ev.approvalRef = row.evidence_ref;
    if (row.note) ev.note = row.note;
  }
  else if (row.note) ev.note = row.note;
  return ev;
}
function rowMatchesEvent(row, ev) {
  if (!row || row.event !== ev.type) return false;
  if (ev.type === 'LAND') return row.evidence_ref === (ev.evidenceRef ?? '');
  if (ev.type === 'GATE') return row.note === (ev.question ?? '');
  if (ev.type === 'GATE_REJECT' || ev.type === 'HOLD' || ev.type === 'BLOCK') return row.note === (ev.reason ?? '');
  if (ev.type === 'RESUME' || ev.type === 'REPROPOSE' || ev.type === 'GATE_APPROVE') {
    if (ev.approvalRef && row.evidence_ref !== ev.approvalRef) return false;
    return !ev.note || row.note === ev.note;
  }
  return true;
}
function insertLedgerRow(nodeId, seq, rec, note, evidenceRef) {
  const existing = sqlRows(`SELECT seq FROM continuum_transitions WHERE node_id = ${lit(nodeId)} AND seq = ${seq}`);
  if (existing.length) return false;
  const origin = rec.origin ?? '';
  try {
    sql(`INSERT INTO continuum_transitions (node_id, graph_id, seq, from_state, to_state, event, origin_state, evidence_ref, at, note) VALUES (${lit(nodeId)}, ${lit(graphOf(nodeId))}, ${seq}, ${lit(rec.from)}, ${lit(rec.to)}, ${lit(rec.event)}, ${origin ? lit(origin) : 'NULL'}, ${evidenceRef ? lit(evidenceRef) : 'NULL'}, ${lit(rec.at)}, ${lit(note ?? '')})`);
  } catch (e) {
    // Only a PK (node_id, seq) duplicate is an idempotent replay (F-11);
    // any other insertion error propagates, never silently swallowed.
    if (/duplicate|primary key|unique|constraint/i.test(String(e?.stderr ?? e?.message ?? e))
        && sqlRows(`SELECT seq FROM continuum_transitions WHERE node_id = ${lit(nodeId)} AND seq = ${seq}`).length) return false;
    throw e;
  }
  return true;
}
function publishFlow(nodeId, seq, rec) {
  publish(`continuum.machine.${nodeId}`, { node_id: nodeId, seq, ...rec }, `${nodeId}#${seq}`);
}
function reconcileActor(actor, nodeId) {
  const rows = ledgerRows(nodeId);
  const hist = actor.getSnapshot().context.history;
  const replayed = [];
  if (rows.length > hist.length) {
    for (const row of rows.slice(hist.length)) {
      actor.send(eventFromLedgerRow(row));
      const h = actor.getSnapshot().context.history;
      if (h.length !== row.seq) throw new Error(`ledger replay refused ${row.event} at seq ${row.seq} for ${nodeId}`);
      replayed.push(row);
    }
    persistSnapshot(actor, nodeId);
  } else if (rows.length < hist.length) {
    for (let i = rows.length; i < hist.length; i++) {
      const rec = hist[i];
      insertLedgerRow(nodeId, i + 1, rec, rec.note ?? '', rec.event === 'LAND' ? (rec.evidenceRef ?? rec.note ?? '') : (rec.approvalRef ?? ((rec.event === 'GATE_APPROVE' || rec.event === 'RESUME' || rec.event === 'REPROPOSE' || rec.event === 'ACTIVATE') && String(rec.note ?? '').startsWith('ledger://receipts/') ? (rec.note ?? '') : '')));
      publishFlow(nodeId, i + 1, rec);
    }
  }
  return replayed;
}
function mirrorTransition(actor, nodeId, ev) {
  const before = actor.getSnapshot().context.history.length;
  actor.send(ev);
  const h = actor.getSnapshot().context.history;
  if (h.length === before) return null;
  const rec = h[h.length - 1];
  const evidenceRef = rec.event === 'LAND' ? (ev.evidenceRef ?? rec.evidenceRef ?? '')
    : (rec.event === 'GATE_APPROVE' || rec.event === 'RESUME' || rec.event === 'REPROPOSE' || rec.event === 'ACTIVATE') ? (ev.approvalRef ?? rec.approvalRef ?? '') : '';
  insertLedgerRow(nodeId, h.length, rec, rec.note ?? ev.note ?? '', evidenceRef);
  publishFlow(nodeId, h.length, rec);
  return rec;
}
function persistSnapshot(actor, nodeId) {
  const snap = actor.getSnapshot();
  const ctx = snap.context;
  // One sql() call in one transaction: no window where the only
  // snapshot row is deleted and the replacement not yet inserted.
  sql(`BEGIN TRANSACTION; DELETE FROM continuum_snapshots WHERE node_id = ${lit(nodeId)}; INSERT INTO continuum_snapshots (node_id, graph_id, state, gate_question, hold_reason, hold_origin, snapshot, kernel_version, saved_at) VALUES (${lit(nodeId)}, ${lit(graphOf(nodeId))}, ${lit(snap.value)}, ${lit(ctx.gateQuestion)}, ${lit(ctx.holdReason)}, ${lit(ctx.holdOrigin)}, ${lit(JSON.stringify(actor.getPersistedSnapshot()))}, ${lit(`${KERNEL_VERSION}/${PHASE_MACHINE_VERSION}`)}, ${lit(now())}); COMMIT`);
}
function freshActor(nodeId, title, owner) {
  return createActor(phaseStateMachine, { input: { nodeId, title: title ?? nodeId, owner: owner ?? '' } }).start();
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
const sanitiseJs = (s) => [...String(s ?? '')].map((ch) => (/^[A-Za-z0-9]$/.test(ch) && ch.length === 1 && ch.charCodeAt(0) < 128 ? ch : `-${ch.codePointAt(0).toString(16).padStart(4, '0')}-`)).join('') || '-0000-';
function resolveEvidence(ref, nodeId = '', ev = null) {
  if (!ref) return null;
  const m = /^ledger:\/\/receipts\/(.+)$/.exec(ref);
  if (!m) return null;
  // Existence alone is not authenticity -- tool/outcome must be an
  // adapter verifier tool, caller must be that tool's authenticated
  // caller, a phase-verifier receipt must cite the 64-hex digest its
  // id binds, a task-verdicts receipt must cite envelope digests, and
  // for swarm nodes the receipt correlation must bind to the node's graph.
  const rows = sqlRows(`SELECT receipt_id, tool, outcome, detail, caller, correlation_id FROM continuum_receipts WHERE receipt_id = ${lit(m[1])}`);
  if (!rows.length) return null;
  const [id, tool, outcome, detail, caller, correlation] = rows[0];
  if (!RECEIPT_TOOLS.has(tool) || !RECEIPT_OUTCOMES.has(outcome)) return null;
  // F-2: bind evidence tool to node kind; swarm-ruling never LANDs a swarm node.
  {
    const g = graphOf(nodeId ?? '');
    if (g.startsWith('swarm-phases-') && tool !== 'swarm-phase-verifier') return null;
    if (g.startsWith('swarm-tasks-') && tool !== 'swarm-task-gate-verdicts') return null;
    if ((g.startsWith('swarm-phases-') || g.startsWith('swarm-tasks-')) && tool === 'swarm-ruling') return null;
  }
  if (TOOL_CALLERS[tool] && (caller ?? '') !== TOOL_CALLERS[tool]) return null;
  if (tool === 'swarm-phase-verifier') {
    const digests = String(detail ?? '').match(/[0-9a-f]{64}/g) ?? [];
    if (!digests.length || !digests.some((d) => id.endsWith(d.slice(0, 32)))) return null;
  }
  if (tool === 'swarm-task-gate-verdicts' && !/[0-9a-f]{64}/.test(detail ?? '')) return null;
  const graph = graphOf(nodeId ?? '');
  for (const prefix of ['swarm-phases-', 'swarm-tasks-']) {
    if (graph.startsWith(prefix)) {
      if (!correlation || sanitiseJs(correlation) !== graph.slice(prefix.length)) return null;
      // F-1: bind the receipt to THIS phase/task subject, not merely the
      // correlation. The adapter-minted id is
      // rcpt-swarm-<san corr>-<san subject>-<suffix> and the detail cites
      // the subject; a receipt minted for a different phase/task under
      // the same correlation never LANDs this node.
      const nodeSeg = String(nodeId ?? '').split('/')[1] ?? '';
      const subjectSan = nodeSeg.replace(/^(phase|task)-/, '');
      const subjectRaw = desanitiseJs(subjectSan);
      const expectedPrefix = `rcpt-swarm-${graph.slice(prefix.length)}-${subjectSan}-`;
      if (!subjectSan || !id.startsWith(expectedPrefix)) return null;
      if (!containsDelimitedToken(detail, subjectRaw)
          && !containsDelimitedToken(detail, subjectSan)) return null;
      if (tool === 'swarm-phase-verifier') {
        // F-1/F-3: id must be exactly rcpt-swarm-<corr>-<subject>-<first32
        // of the digest> where detail is the adapter's exact verifier
        // template naming THIS subject, THIS correlation and the digest
        // — not any internally consistent 64-hex a caller cites.
        const digests = String(detail ?? '').match(/[0-9a-f]{64}/g) ?? [];
        if (id.length !== expectedPrefix.length + 32
            || !digests.some((d) => id === expectedPrefix + d.slice(0, 32))) return null;
        const tmpl = /^swarm phase verifier digest ([0-9a-f]{64}) \(64-hex\); phase (.+?); correlation (.+?); verdict (\S+)(?:;.*)?$/.exec(String(detail ?? ''));
        if (!tmpl) return null;
        if (tmpl[2] !== subjectRaw && tmpl[2] !== subjectSan) return null;
        if (tmpl[3] !== correlation) return null;
        if (id !== expectedPrefix + tmpl[1].slice(0, 32)) return null;
      }
      if (tool === 'swarm-task-gate-verdicts') {
        // F-3: bind to the current episode exactly as the adapter's
        // _task_receipt_with_digests mints it: detail must name subject
        // and correlation, carry the transition/verdicts_since/attempt/
        // rework binding, cite the envelope digests, and the receipt id
        // suffix must recompute from those digests+binding. A genuine
        // receipt minted for a different episode/digest set fails.
        const det = String(detail ?? '');
        if (!containsDelimitedToken(det, subjectRaw)
            && !containsDelimitedToken(det, subjectSan)) return null;
        if (!containsDelimitedToken(det, correlation)) return null;
        const bindM = det.match(/transition ([^;]+); verdicts_since ([^;]+); attempt ([^;]+); rework_loops ([^;\s]+)/);
        if (!bindM) return null;
        const binding = `transition ${bindM[1]}; verdicts_since ${bindM[2]}; attempt ${bindM[3]}; rework_loops ${bindM[4]}`;
        let seed = null;
        const appM = det.match(/envelope digests: ([0-9a-f]{64}(?:, [0-9a-f]{64})*)/);
        if (det.startsWith('signed gate verdict envelopes')) {
          if (!appM) return null;
          seed = `${appM[1].split(', ').join(',')};${binding}`;
        } else {
          const doneM = det.match(/verdict envelope digests: ([0-9a-f]{64}(?:, [0-9a-f]{64})*)/);
          if (!doneM) return null;
          const resM = det.match(/;\s*recorded result digest ([0-9a-f]{64})/);
          seed = `verdict envelope digests: ${doneM[1]};${binding}` + (resM ? `;recorded result digest ${resM[1]}` : '');
        }
        const short = createHash('sha256').update(seed).digest('hex').slice(0, 32);
        if (id !== expectedPrefix + short) return null;
      }
    }
  }
  // F-1/F-2: LAND evidence is single-use; an already-consumed receipt
  // never lands another episode.
  const consumedEvidence = sqlRows(`SELECT node_id FROM continuum_transitions WHERE evidence_ref = ${lit(ref)}`);
  if (consumedEvidence.length) {
    let exempt = false;
    if (ev && nodeId) {
      const rows = ledgerRows(nodeId);
      const last = rows[rows.length - 1];
      exempt = Boolean(last && consumedEvidence.every(([n]) => n === nodeId) && rowMatchesEvent(last, ev));
    }
    if (!exempt) return null;
  }
  return id;
}
function receiptRow(ref) {
  const m = /^ledger:\/\/receipts\/(.+)$/.exec(ref ?? '');
  if (!m || !RECEIPT_ID_RE.test(m[1])) return null;
  const rows = sqlRows(`SELECT receipt_id, tool, outcome, detail, caller, correlation_id, ts FROM continuum_receipts WHERE receipt_id = ${lit(m[1])}`);
  if (!rows.length) return null;
  const [id, tool, outcome, detail, caller, correlation, ts] = rows[0];
  return { id, tool, outcome: outcome ?? '', detail: detail ?? '', caller: caller ?? '', correlation: correlation ?? '', ts: ts ?? '' };
}
// Approval resolution stricter than LAND resolution, and bound to the
// gated node: when an expected correlation/subject is given, the
// receipt must have been issued for exactly that correlation and must
// name that phase/task in its id or detail.
function containsDelimitedToken(text, needle) {
  // F-2: exact delimited token, never a substring: '9.1' must not match
  // inside '9.10'/'19.1', nor 'T1' inside 'T10'.
  if (!needle) return false;
  const esc = String(needle).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  // F-7: '-' is a delimiter (sanitised ids are hyphen-joined), so a
  // subject inside rcpt-...-<sanitised>-<digest> or 'phase-9.1' matches.
  return new RegExp(`(?:^|[^A-Za-z0-9._])${esc}(?![A-Za-z0-9._])`).test(String(text ?? ''));
}
function resolveApproval(ref, expectedCorrelation = '', expectedSubject = '') {
  const row = receiptRow(ref);
  if (!row) return null;
  if (!APPROVAL_TOOLS.has(row.tool) || !APPROVAL_OUTCOMES.has(row.outcome)) return null;
  if (!expectedCorrelation || row.correlation !== expectedCorrelation) return null;
  if (expectedSubject && !containsDelimitedToken(row.detail, expectedSubject)
      && !containsDelimitedToken(row.id, expectedSubject)
      && !containsDelimitedToken(row.id, sanitiseJs(expectedSubject))) return null;
  return row.id;
}
const desanitiseJs = (s) => String(s ?? '').replace(/-([0-9a-f]{4})-/g, (_, h) => String.fromCodePoint(parseInt(h, 16)));
// F-1/F-2: step-mode approval resolution bound to THIS node and THIS
// gating episode, single-use. The receipt must be a pre-existing
// human/external ruling for the node's correlation + subject, minted
// at/after the latest GATE (approve) or HOLD/BLOCK/GATE_REJECT
// (resume) ledger row, and not already consumed as evidence_ref by
// any transition (the node's own last row matching this event is the
// crash-replay exemption).
function resolveApprovalForNode(ref, nodeId, ev) {
  const row = receiptRow(ref);
  if (!row) return null;
  if (!APPROVAL_TOOLS.has(row.tool) || !APPROVAL_OUTCOMES.has(row.outcome)) return null;
  const graph = graphOf(nodeId ?? '');
  const nodeSeg = String(nodeId ?? '').split('/')[1] ?? '';
  let prefix = null;
  for (const p of ['swarm-phases-', 'swarm-tasks-']) if (graph.startsWith(p)) prefix = p;
  if (!prefix) return null;
  if (!row.correlation || sanitiseJs(row.correlation) !== graph.slice(prefix.length)) return null;
  const subjectSan = nodeSeg.replace(/^(phase|task)-/, '');
  const subjectRaw = desanitiseJs(subjectSan);
  if (!containsDelimitedToken(row.detail, subjectRaw)
      && !containsDelimitedToken(row.detail, subjectSan)
      && !containsDelimitedToken(row.id, subjectRaw)
      && !containsDelimitedToken(row.id, subjectSan)) return null;
  const rows = ledgerRows(nodeId);
  // F-6: exact type picks its gating set; unknown type (adapter
  // pre-check without an event) requires minted at/after the LATEST
  // gating row of any kind, never a GATE_APPROVE default.
  const gating = ev?.type === 'GATE_APPROVE' ? ['GATE']
    : ev?.type === 'RESUME' ? ['BLOCK', 'HOLD', 'GATE_REJECT']
    : !ev?.type ? ['GATE', 'BLOCK', 'HOLD', 'GATE_REJECT']
    : ['BLOCK', 'HOLD', 'GATE_REJECT'];
  const gateRow = [...rows].reverse().find((r) => gating.includes(r.event));
  if (gateRow) {
    if (!row.ts || !gateRow.at) return null;
    const rt = Date.parse(row.ts), gt = Date.parse(gateRow.at);
    if (Number.isNaN(rt) || Number.isNaN(gt)) return null;
    if (rt < gt) return null; // prior-episode approval: replay refused
  }
  const consumed = sqlRows(`SELECT node_id, seq, event, note FROM continuum_transitions WHERE evidence_ref = ${lit(ref)}`);
  if (consumed.length) {
    const last = rows[rows.length - 1];
    const crashReplay = last && consumed.every(([n]) => n === nodeId)
      && rowMatchesEvent(last, ev ?? {});
    if (!crashReplay) return null; // single-use: already consumed
  }
  return row.id;
}
function heldOriginBefore(rows, idx) {
  for (let i = idx - 1; i >= 0; i--) if (rows[i].to_state === 'held') return rows[i].origin_state ?? '';
  return '';
}
function currentHeldOrigin(nodeId, rows) {
  const last = rows[rows.length - 1];
  if (last && last.to_state === 'held') return last.origin_state ?? '';
  try {
    const srows = sqlRows(`SELECT state, hold_origin FROM continuum_snapshots WHERE node_id = ${lit(nodeId)}`);
    if (srows.length && srows[0][0] === 'held') return srows[0][1] ?? '';
  } catch { /* ledger truth above already consulted */ }
  return '';
}
function gatedBypassBlocked(nodeId, ev) {
  const rows = ledgerRows(nodeId);
  if (ev.type === 'REPROPOSE') {
    const last = rows[rows.length - 1];
    if (last && last.event === 'REPROPOSE' && last.evidence_ref) return false;
    if (last && last.event === 'REPROPOSE') return heldOriginBefore(rows, rows.length - 1) === 'gated';
    return currentHeldOrigin(nodeId, rows) === 'gated';
  }
  if (ev.type === 'ACTIVATE') {
    const last = rows[rows.length - 1];
    if (!last || last.event !== 'REPROPOSE' || last.evidence_ref) return false;
    return heldOriginBefore(rows, rows.length - 1) === 'gated';
  }
  return false;
}
function gatedUnapprovedRepropose(nodeId) {
  try {
    const rows = ledgerRows(nodeId);
    const last = rows[rows.length - 1];
    return Boolean(last && last.event === 'REPROPOSE' && !last.evidence_ref && heldOriginBefore(rows, rows.length - 1) === 'gated');
  } catch { return false; }
}
function assertToolToken(tool) {
  // Per-tool auth (F-4/F-5): the generic bridge token alone never
  // mints a verifier/verdict receipt. Fail closed when the per-tool
  // token is not configured for this bridge.
  const expected = TOOL_SEED_TOKENS[tool];
  if (!expected) {
    throw new Error(`seed-receipt: per-tool token for '${tool}' not configured (fail closed)`);
  }
  if (TOOL_CALLER_TOKENS[tool] !== expected) {
    throw new Error(`seed-receipt: caller not authorised for tool '${tool}' (per-tool token required)`);
  }
}
function seedReceipt(receiptId, tool, outcome, detail, correlation = '') {
  validateReceiptId(receiptId);
  // Human-approval/external-ruling receipts are minted only by their
  // external writers, never by any holder of a bridge/seed token.
  if (APPROVAL_TOOLS.has(tool)) throw new Error(`seed-receipt: approval tool '${tool}' may not be seeded via the bridge`);
  if (!RECEIPT_TOOLS.has(tool)) throw new Error(`seed-receipt: tool '${tool}' not allowed`);
  assertToolToken(tool);
  if (!RECEIPT_OUTCOMES.has(outcome)) throw new Error(`seed-receipt: outcome '${outcome}' not allowed`);
  if (!receiptId || !detail) throw new Error('seed-receipt: receipt_id and detail required');
  // Insert-only (F-1/F-11): never DELETE+replace an existing receipt; an
  // identical replay is a no-op, a conflicting one is refused.
  const existing = sqlRows(`SELECT tool, outcome, detail, correlation_id FROM continuum_receipts WHERE receipt_id = ${lit(receiptId)}`);
  if (existing.length) {
    const [t, o, d, c] = existing[0];
    if (t === tool && o === outcome && d === detail && (c ?? '') === (correlation ?? '')) return;
    throw new Error(`seed-receipt: receipt '${receiptId}' already exists with different contents`);
  }
  sql(`INSERT INTO continuum_receipts (receipt_id, ts, correlation_id, caller, tool, outcome, detail) VALUES (${lit(receiptId)}, ${lit(now())}, ${lit(correlation)}, ${lit(TOOL_CALLERS[tool])}, ${lit(tool)}, ${lit(outcome)}, ${lit(detail)})`);
}
function ensureGraph(graphId, title, owner) {
  const existing = sqlRows(`SELECT graph_id, owner FROM continuum_graphs WHERE graph_id = ${lit(graphId)}`);
  if (existing.length) {
    const existingOwner = existing[0][1] ?? '';
    if (owner && existingOwner && existingOwner !== owner) {
      throw new Error(`owner mismatch for graph '${graphId}': stored '${existingOwner}' != '${owner}'`);
    }
    return;
  }
  try {
    sql(`INSERT INTO continuum_graphs (graph_id, title, owner, kernel_version, machine_version, created_at) VALUES (${lit(graphId)}, ${lit(title)}, ${lit(owner)}, ${lit(KERNEL_VERSION)}, ${lit(PHASE_MACHINE_VERSION)}, ${lit(now())})`);
  } catch (e) {
    if (sqlRows(`SELECT graph_id FROM continuum_graphs WHERE graph_id = ${lit(graphId)}`).length) return;
    throw e;
  }
}
function assertOwner(actor, owner) {
  // F-1: owner is mandatory on write modes; empty owner never matches.
  if (!owner) throw new Error('owner required for create/step');
  const ctxOwner = actor.getSnapshot().context.owner ?? '';
  if (ctxOwner && ctxOwner !== owner) {
    throw new Error(`owner mismatch for node: stored '${ctxOwner}' != '${owner}'`);
  }
  if (!ctxOwner) throw new Error(`owner mismatch for node: stored owner empty != '${owner}'`);
}

const mode = process.argv[2];
const out = { mode, kernel: KERNEL_VERSION, phase_machine: PHASE_MACHINE_VERSION, results: [] };

if (mode === 'ensure-schema') {
  assertCallerToken();
  const raw = readFileSync(`${HERE}/continuum_schema.sql`, 'utf8');
  const stmts = raw.split('\n').filter((l) => !l.trim().startsWith('--')).join('\n').split(/;\s*\n/).map((s) => s.trim()).filter((s) => s.startsWith('CREATE TABLE'));
  for (const s of stmts) sql(s);
  const tables = sqlRows(`SHOW TABLES`).map((r) => r[0]).filter((t) => t.startsWith('continuum_'));
  out.results.push({ applied: stmts.length, continuum_tables: tables });
  console.log(JSON.stringify(out, null, 1));
} else if (mode === 'seed-receipt') {
  assertCallerToken();
  const [, , , id, tool, outcome, detail, correlation] = process.argv;
  seedReceipt(id, tool, outcome, detail, correlation ?? '');
  out.results.push({ receipt: id, resolves: Boolean(resolveEvidence(`ledger://receipts/${id}`)) });
  console.log(JSON.stringify(out, null, 1));
} else if (mode === 'create') {
  assertCallerToken();
  assertMachine();
  const [, , , nodeId, title, owner] = process.argv;
  validateNodeId(nodeId);
  if (!owner) throw new Error('owner required for create');
  if (!swarmOwnerOk(nodeId, owner)) throw new Error('bridge caller not authorised: per-owner token required for swarm nodes');
  ensureGraph(graphOf(nodeId), title ?? nodeId, owner ?? '');
  const existing = restoreActor(nodeId);
  if (existing) {
    assertOwner(existing, owner);
    reconcileActor(existing, nodeId);
    console.log(JSON.stringify({ node_id: nodeId, state: String(existing.getSnapshot().value), history: existing.getSnapshot().context.history.length, created: false }));
  } else {
    const actor = freshActor(nodeId, title, owner);
    const replayed = reconcileActor(actor, nodeId); // rebuild from ledger if snapshot was lost
    if (replayed.length) {
      console.log(JSON.stringify({ node_id: nodeId, state: String(actor.getSnapshot().value), history: actor.getSnapshot().context.history.length, created: false }));
    } else {
      persistSnapshot(actor, nodeId);
      console.log(JSON.stringify({ node_id: nodeId, state: String(actor.getSnapshot().value), history: 0, created: true }));
    }
  }
} else if (mode === 'step') {
  assertCallerToken();
  const [, , , nodeId, title, owner, eventFile] = process.argv;
  validateNodeId(nodeId);
  if (!owner) throw new Error('owner required for step');
  if (!swarmOwnerOk(nodeId, owner)) { console.log(JSON.stringify({ refused: true, why: 'per-owner token required for swarm nodes' })); process.exit(3); }
  ensureGraph(graphOf(nodeId), title ?? nodeId, owner ?? '');
  const ev = { ...JSON.parse(readFileSync(eventFile, 'utf8')) };
  ev.at = now();
  // Guard §4.1 / discipline step (3): LAND resolves evidence BEFORE the actor.
  if (ev.type === 'LAND' && !resolveEvidence(ev.evidenceRef, nodeId, ev)) {
    console.log(JSON.stringify({ refused: true, why: `evidence ref does not resolve: ${ev.evidenceRef ?? '(empty)'}` }));
    process.exit(3);
  }
  // F-2: GATE_APPROVE/RESUME likewise resolve BEFORE the actor: the
  // generic bridge token alone never approves/resumes a gated/held node.
  if ((ev.type === 'GATE_APPROVE' || ev.type === 'RESUME')
      && !resolveApprovalForNode(ev.approvalRef, nodeId, ev)) {
    console.log(JSON.stringify({ refused: true, why: `approval ref does not resolve for ${ev.type}: ${ev.approvalRef ?? '(empty)'}` }));
    process.exit(3);
  }
  if ((ev.type === 'REPROPOSE' || ev.type === 'ACTIVATE') && gatedBypassBlocked(nodeId, ev)
      && !resolveApprovalForNode(ev.approvalRef, nodeId, ev)) {
    console.log(JSON.stringify({ refused: true, why: `approval ref does not resolve for ${ev.type} from gated hold: ${ev.approvalRef ?? '(empty)'}` }));
    process.exit(3);
  }
  // F-1: local-episode binding for every direct swarm step that can
  // land/approve/resume/re-enter — a genuine receipt for another
  // episode, or a gated/unpassed committed row, refuses here.
  if (['LAND', 'GATE_APPROVE', 'RESUME', 'REPROPOSE', 'ACTIVATE'].includes(ev.type)
      && !localEpisodeOk(nodeId, ev)) {
    console.log(JSON.stringify({ refused: true, why: `local episode does not bind for ${ev.type}: committed PhaseStateStore/TaskStore row not in claimed episode` }));
    process.exit(3);
  }
  assertMachine();
  const actor = restoreActor(nodeId) ?? freshActor(nodeId, title, owner);
  assertOwner(actor, owner);
  const replayed = reconcileActor(actor, nodeId);
  const stateBefore = String(actor.getSnapshot().value);
  const lastRow = replayed[replayed.length - 1];
  if (lastRow && rowMatchesEvent(lastRow, ev)) {
    // Crash after ledger insert/publish but before persist, replayed:
    // snapshot rebuilt above; republish (deduped by seq id) and succeed.
    const rec = actor.getSnapshot().context.history[actor.getSnapshot().context.history.length - 1];
    publishFlow(nodeId, lastRow.seq, rec);
    console.log(JSON.stringify({ state: String(actor.getSnapshot().value), history: actor.getSnapshot().context.history.length, record: rec }));
  } else {
    const rec = mirrorTransition(actor, nodeId, ev);
    if (!rec) {
      console.log(JSON.stringify({ refused: true, why: `machine refused ${ev.type} in state ${stateBefore} (illegal transition or empty-evidence guard)` }));
      process.exit(3);
    }
    persistSnapshot(actor, nodeId);
    console.log(JSON.stringify({ state: String(actor.getSnapshot().value), history: actor.getSnapshot().context.history.length, record: rec }));
  }
} else if (mode === 'receipt') {
  assertCallerToken();
  // Read-only resolution check (F-6): does this receipt id resolve
  // under the same rules LAND evidence must pass?
  const id = process.argv[3];
  const expectedCorrelation = process.argv[4] ?? '';
  const expectedSubject = process.argv[5] ?? '';
  const row = receiptRow(`ledger://receipts/${id}`);
  // F-2: optional node/event context ([6]=nodeId, [7]=eventType) so the
  // adapter's pre-checks honour the same crash-replay exemption as step:
  // a receipt consumed only by this node's last ledger row matching this
  // event still resolves, letting step reconcile snapshot vs ledger.
  const nodeArg = process.argv[6] ?? '';
  const evTypeArg = process.argv[7] ?? '';
  const refFull = `ledger://receipts/${id}`;
  let landEv = evTypeArg === 'LAND' ? { type: 'LAND', evidenceRef: refFull } : null;
  let apprEv = null;
  if (nodeArg && !landEv) {
    try {
      const rowsL = ledgerRows(nodeArg);
      const lastL = rowsL[rowsL.length - 1];
      let t = evTypeArg || (lastL && lastL.evidence_ref === refFull ? lastL.event : '');
      if (!t) {
        // F-3 (Round 8): first-use approval — receipt not yet consumed
        // by any ledger row. Derive the event from the node's LATEST
        // gating row (GATE -> GATE_APPROVE, BLOCK/HOLD/GATE_REJECT ->
        // RESUME) so timing is checked against that gating episode,
        // never defaulted and never skipped.
        const g = [...rowsL].reverse().find((r) => ['GATE', 'BLOCK', 'HOLD', 'GATE_REJECT'].includes(r.event));
        if (g) t = g.event === 'GATE' ? 'GATE_APPROVE' : 'RESUME';
      }
      if (t === 'LAND') landEv = { type: 'LAND', evidenceRef: refFull };
      else if (t) apprEv = { type: t, approvalRef: refFull };
    } catch { /* ledger unreachable: fail closed via unbound checks */ }
  }
  if (apprEv && !evTypeArg) { /* derived above */ }
  else if (nodeArg && evTypeArg && evTypeArg !== 'LAND') apprEv = { type: evTypeArg, approvalRef: refFull };
  const consumedNodes = id ? sqlRows(`SELECT node_id FROM continuum_transitions WHERE evidence_ref = ${lit(refFull)}`).map((r) => r[0]) : [];
  // F-8: approval timing is checked for the REQUESTED event only (or the
  // event of the consuming last row), never GATE_APPROVE-or-RESUME.
  const apprType = landEv ? '' : (apprEv?.type || evTypeArg || '');  // F-6: no GATE_APPROVE default
  const approvalResolves = nodeArg
    ? Boolean(apprType && resolveApprovalForNode(refFull, nodeArg, { type: apprType, approvalRef: refFull }))
    : Boolean(resolveApproval(refFull, expectedCorrelation, expectedSubject));
  console.log(JSON.stringify({ receipt_id: id, resolves: Boolean(resolveEvidence(refFull, nodeArg, landEv)), approval_resolves: approvalResolves, tool: row?.tool ?? '', outcome: row?.outcome ?? '', caller: row?.caller ?? '', correlation: row?.correlation ?? '', detail: row?.detail ?? '', ts: row?.ts ?? '', consumed: Boolean(consumedNodes.length), consumed_nodes: consumedNodes }));
} else if (mode === 'state') {
  assertCallerToken();
  const nodeId = process.argv[3];
  validateNodeId(nodeId);
  const rows = sqlRows(`SELECT state, gate_question, hold_reason, hold_origin, kernel_version, saved_at FROM continuum_snapshots WHERE node_id = ${lit(nodeId)}`);
  if (!rows.length) {
    console.log(JSON.stringify({ exists: false, node_id: nodeId }));
  } else {
    const [state, gate_question, hold_reason, hold_origin, kernel_version, saved_at] = rows[0];
    const count = Number(sqlRows(`SELECT count() FROM continuum_transitions WHERE node_id = ${lit(nodeId)}`)[0][0]);
    console.log(JSON.stringify({ exists: true, node_id: nodeId, state, gate_question, hold_reason, hold_origin, kernel_version, saved_at, transitions: count, gated_unapproved_repropose: gatedUnapprovedRepropose(nodeId) }));
  }
} else if (mode === 'board') {
  assertCallerToken();
  const prefix = process.argv[3] ?? '';
  validatePrefix(prefix);
  const board = sqlRows(`SELECT node_id, state, gate_question, hold_reason, hold_origin FROM continuum_snapshots WHERE node_id LIKE ${lit(`${likeEscape(prefix)}%`)} ESCAPE '\\' AND state IN ('held', 'gated') ORDER BY node_id`);
  out.results = board.map(([node_id, state, gate_question, hold_reason, hold_origin]) => ({ node_id, state, gate_question, hold_reason, hold_origin }));
  console.log(JSON.stringify(out, null, 1));
} else {
  throw new Error(`unknown mode ${mode}`);
}
