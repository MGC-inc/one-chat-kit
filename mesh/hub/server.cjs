'use strict';
// メッシュのまとめ役（ハブ）。どの機械があり、誰が誰へつないでよいかを覚え、外から見えるアドレスを教え合わせる。
// 通信の中身はここを通らない（機械どうしが WireGuard で直接つながる）。Node 22.5 以上だけで動き、追加の部品は要らない。
// 起動と鍵づくりは setup.py がする。
const http = require('node:http');
const { DatabaseSync } = require('node:sqlite');
const path = require('node:path');
const fs = require('node:fs');
const crypto = require('node:crypto');
const { execFile } = require('node:child_process');

const PORT = process.env.PORT || 8790;
const HOST = process.env.HOST || '127.0.0.1';
const NET = process.env.MESH_NET_PREFIX || '10.77.1'; // 先頭3つの数字。mesh.py の 10.77.0 とは別にしてある
const PUBLIC_PATH = (process.env.MESH_PUBLIC_PATH || '').replace(/\/+$/, ''); // https://example.com/mesh の下に置くときは /mesh
const OPERATOR_USER = process.env.MESH_OPERATOR_USER || '';
const ADMIN_DEVICE = process.env.MESH_ADMIN_DEVICE || ''; // 新しい機械へ、最初からつないでよい機械
const RELAY_DEVICE = process.env.MESH_RELAY_DEVICE || ''; // 新しい機械から、いつもつないでよい機械（常に動いている1台など）
const DB_PATH = process.env.DB_PATH || path.join(__dirname, 'data', 'mesh.db');
const BOOTSTRAP_DIR = path.join(__dirname, 'public', 'bootstrap');
const LOG_DIR = process.env.MESH_LOG_DIR || path.join(__dirname, 'logs', 'mesh');
const BROKER_TOKEN = process.env.BROKER_TOKEN || '';
const ADMIN_TOKEN = process.env.ADMIN_TOKEN || '';
const HEARTBEAT_FRESH_MS = Number(process.env.HEARTBEAT_FRESH_MS || 120000);
const ONLINE_MS = Number(process.env.ONLINE_MS || 900000);
const OFFLINE_ALERT_MS = Number(process.env.OFFLINE_ALERT_MS || 900000);
const ALERT_TIMEOUT_MS = Number(process.env.MESH_ALERT_TIMEOUT_MS || 5000);
const LOG_MAX_BYTES = Number(process.env.MESH_LOG_MAX_BYTES || 262144);
const LOG_MAX_FILES = Number(process.env.MESH_LOG_MAX_FILES || 5);
const SIGNAL_MAX_REPORTS = Number(process.env.MESH_SIGNAL_MAX_REPORTS || 12);
const SIGNAL_MAX_STRING_BYTES = Number(process.env.MESH_SIGNAL_MAX_STRING_BYTES || 1200);
const SIGNAL_MAX_ARRAY_ITEMS = Number(process.env.MESH_SIGNAL_MAX_ARRAY_ITEMS || 8);
// 知らせ先。SlackやDiscordの Incoming Webhook のURL、または自分のコマンド（MESH_ALERT_TITLE と MESH_ALERT_TEXT で受け取る）
const ALERT_WEBHOOKS = (process.env.MESH_ALERT_WEBHOOK || '').split(',').map((url) => url.trim()).filter(Boolean);
const ALERT_COMMAND = process.env.MESH_ALERT_COMMAND || '';
const ALERT_PRIORITY = (process.env.MESH_ALERT_PRIORITY || '').split(',').map((id) => id.trim()).filter(Boolean);
const ALERTS_ENABLED = process.env.MESH_ALERTS_ENABLED !== '0' && (!!ALERT_WEBHOOKS.length || !!ALERT_COMMAND);
const MESH_REACHABILITY_ALERTS_ENABLED = process.env.MESH_REACHABILITY_ALERTS_ENABLED === '1';
const ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}$/;
const ENDPOINT_RE = /^(\d{1,3}(\.\d{1,3}){3}|[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}):\d{1,5}$/;
const BODY_MAX_BYTES = Number(process.env.MESH_BODY_MAX_BYTES || 32 * 1024 * 1024);
const WG_KEY_RE = /^[A-Za-z0-9+/]{42,44}=$/;
const IPV4_RE = /^\d{1,3}(\.\d{1,3}){3}$/;

process.umask(0o077); // 一覧も記録も、動かしている人だけが読める
fs.mkdirSync(path.dirname(DB_PATH), { recursive: true });
fs.mkdirSync(LOG_DIR, { recursive: true });
const db = new DatabaseSync(DB_PATH);
db.exec(`
  CREATE TABLE IF NOT EXISTS mesh_devices (
    id TEXT PRIMARY KEY,
    label TEXT,
    pubkey TEXT,
    mesh_ip TEXT,
    endpoint TEXT,
    last_seen TEXT,
    signal TEXT,
    enrolled_at TEXT
  );
  CREATE TABLE IF NOT EXISTS mesh_links (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (src, dst)
  );
  CREATE TABLE IF NOT EXISTS mesh_presence_state (
    id TEXT PRIMARY KEY,
    online INTEGER,
    changed_at TEXT,
    alerted_at TEXT
  );
  CREATE TABLE IF NOT EXISTS mesh_alert_dedupe (
    key TEXT PRIMARY KEY,
    last_sent INTEGER
  );
  CREATE TABLE IF NOT EXISTS mesh_projects (
    name TEXT PRIMARY KEY,
    manifest TEXT NOT NULL,
    active_node TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    registered_at TEXT,
    updated_at TEXT
  );
  CREATE TABLE IF NOT EXISTS mesh_project_nodes (
    project TEXT NOT NULL,
    node TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'standby',
    last_report TEXT,
    state TEXT,
    updated_at TEXT,
    PRIMARY KEY (project, node)
  );
  CREATE TABLE IF NOT EXISTS mesh_project_leases (
    project TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    updated_at TEXT
  );
  CREATE TABLE IF NOT EXISTS mesh_project_events (
    project TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    node TEXT NOT NULL,
    event TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (project, seq),
    UNIQUE (project, event_id)
  );
  CREATE TABLE IF NOT EXISTS mesh_project_sync_packets (
    project TEXT NOT NULL,
    checkpoint TEXT NOT NULL,
    seq INTEGER NOT NULL,
    packet_id TEXT NOT NULL,
    source_node TEXT NOT NULL,
    packet TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (project, checkpoint, seq),
    UNIQUE (project, checkpoint, packet_id)
  );
  CREATE TABLE IF NOT EXISTS mesh_project_sync_deliveries (
    project TEXT NOT NULL,
    checkpoint TEXT NOT NULL,
    packet_id TEXT NOT NULL,
    target_node TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    applied_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (project, checkpoint, packet_id, target_node)
  );
  CREATE TABLE IF NOT EXISTS mesh_project_sync_runs (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    checkpoint TEXT NOT NULL,
    source_node TEXT,
    target_nodes TEXT,
    status TEXT NOT NULL,
    message TEXT,
    started_at TEXT,
    finished_at TEXT
  );
`);

const online = (d) => !!(d && d.last_seen && Date.now() - new Date(d.last_seen).getTime() < ONLINE_MS);
const fresh = (d) => !!(d && d.last_seen && Date.now() - new Date(d.last_seen).getTime() < HEARTBEAT_FRESH_MS);

function heartbeatAge(d) {
  if (!d || !d.last_seen) return null;
  const age = Date.now() - new Date(d.last_seen).getTime();
  return Number.isFinite(age) ? Math.max(0, age) : null;
}
function presence(d) {
  const age = heartbeatAge(d);
  if (age == null) return { state: 'never-seen', online: false, fresh: false, age_ms: null };
  if (age < HEARTBEAT_FRESH_MS) return { state: 'online', online: true, fresh: true, age_ms: age };
  if (age < ONLINE_MS) return { state: 'stale-heartbeat', online: true, fresh: false, age_ms: age };
  return { state: 'offline', online: false, fresh: false, age_ms: age };
}

function getDevice(id) {
  return db.prepare('SELECT * FROM mesh_devices WHERE id = ?').get(id) || null;
}
function validPrivateIp(ip) {
  if (!IPV4_RE.test(String(ip || ''))) return false;
  const parts = String(ip).split('.').map(Number);
  if (parts.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return false;
  return parts[0] === 10 ||
    (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31) ||
    (parts[0] === 192 && parts[1] === 168);
}
function cleanLanIp(ip) {
  const value = String(ip || '').trim();
  return validPrivateIp(value) ? value : '';
}
function cleanActualMeta(actual) {
  if (!actual || typeof actual !== 'object') return null;
  const out = {};
  for (const [key, limit] of Object.entries({
    host: 120,
    user: 80,
    home: 240,
    config_path: 300,
    wg_conf: 300,
    wg_port: 12,
    ensure_upnp: 8,
    health_level: 20,
    health_disk: 80,
    health_memory: 80,
    health_load: 80,
    health_checked_at: 40,
  })) {
    if (actual[key] == null) continue;
    out[key] = String(actual[key]).slice(0, limit);
  }
  return Object.keys(out).length ? out : null;
}
function updatePresence(id, endpoint, meta = {}) {
  const current = getDevice(id);
  const nextEndpoint = endpoint || (current && current.endpoint) || '';
  db.prepare('UPDATE mesh_devices SET endpoint = ?, last_seen = ? WHERE id = ?')
    .run(nextEndpoint, new Date().toISOString(), id);
  const lanIp = cleanLanIp(meta.lan_ip);
  const patch = {};
  if (lanIp) patch.lan_ip = lanIp;
  const actual = cleanActualMeta(meta.actual);
  if (actual) patch.actual = actual;
  if (Object.keys(patch).length) mergeSignal(id, patch);
  notePresence(id, true).catch((e) => console.error('presence notify failed:', e && e.message ? e.message : e));
  return getDevice(id);
}
function setSignal(id, signal) {
  db.prepare('UPDATE mesh_devices SET signal = ? WHERE id = ?')
    .run(signal == null ? null : JSON.stringify(compactSignal(signal)), id);
}
function mergeSignal(id, patch) {
  const cur = parseSignal(getDevice(id)) || {};
  setSignal(id, compactSignal({ ...cur, ...patch }));
}
function allDevices() {
  return db.prepare('SELECT * FROM mesh_devices').all();
}
function enrollDevice({ id, label, pubkey, mesh_ip, signal }) {
  db.prepare(`
    INSERT INTO mesh_devices (id, label, pubkey, mesh_ip, signal, enrolled_at)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
      label = excluded.label,
      pubkey = excluded.pubkey,
      mesh_ip = excluded.mesh_ip,
      signal = excluded.signal
  `).run(id, label || id, pubkey, mesh_ip, signal == null ? null : JSON.stringify(compactSignal(signal)), new Date().toISOString());
  return getDevice(id);
}
function updateDevice(id, fields) {
  const allowed = ['label', 'pubkey', 'mesh_ip', 'endpoint', 'last_seen', 'signal'];
  const keys = Object.keys(fields).filter((k) => allowed.includes(k));
  if (!keys.length) return getDevice(id);
  const sets = keys.map((k) => `${k} = ?`).join(', ');
  const vals = keys.map((k) => k === 'signal' && fields[k] != null ? JSON.stringify(compactSignal(fields[k])) : fields[k]);
  db.prepare(`UPDATE mesh_devices SET ${sets} WHERE id = ?`).run(...vals, id);
  return getDevice(id);
}
function removeDevice(id) {
  db.prepare('DELETE FROM mesh_devices WHERE id = ?').run(id);
  db.prepare('DELETE FROM mesh_links WHERE src = ? OR dst = ?').run(id, id);
}
function addLink(src, dst) {
  db.prepare('INSERT OR IGNORE INTO mesh_links (src, dst, created_at) VALUES (?, ?, ?)')
    .run(src, dst, new Date().toISOString());
}
function removeLink(src, dst) {
  db.prepare('DELETE FROM mesh_links WHERE src = ? AND dst = ?').run(src, dst);
}
function allLinks() {
  return db.prepare('SELECT src, dst FROM mesh_links').all();
}
function parseSignal(d) {
  if (!d || !d.signal) return null;
  try { return JSON.parse(d.signal); } catch { return null; }
}
function byteLen(value) {
  return Buffer.byteLength(String(value == null ? '' : value));
}
function truncateString(value, maxBytes = SIGNAL_MAX_STRING_BYTES) {
  const text = String(value == null ? '' : value);
  if (byteLen(text) <= maxBytes) return text;
  let out = '';
  for (const ch of text) {
    if (byteLen(out + ch) > maxBytes - 16) break;
    out += ch;
  }
  return `${out}...[truncated]`;
}
function compactValue(value, depth = 0) {
  if (value == null || typeof value === 'boolean' || typeof value === 'number') return value;
  if (typeof value === 'string') return truncateString(value);
  if (Array.isArray(value)) {
    const items = value.slice(0, SIGNAL_MAX_ARRAY_ITEMS).map((item) => compactValue(item, depth + 1));
    if (value.length > SIGNAL_MAX_ARRAY_ITEMS) {
      items.push({ omitted_items: value.length - SIGNAL_MAX_ARRAY_ITEMS });
    }
    return items;
  }
  if (typeof value !== 'object') return String(value);
  if (depth >= 4) return '[truncated object]';
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, compactValue(item, depth + 1)]));
}
function compactReport(report) {
  const data = report && report.data && typeof report.data === 'object' ? { ...report.data } : {};
  if (Array.isArray(data.results)) {
    const results = data.results;
    data.results_count = results.length;
    data.results_failed_count = results.filter((item) => item && item.status && item.status !== 'applied').length;
    data.results_sample = results.slice(0, 5).map((item) => ({
      packet_id: truncateString(item && item.packet_id, 160),
      status: truncateString(item && item.status, 40),
      rc: item && item.rc,
      message: truncateString(item && item.message, 240),
    }));
    delete data.results;
  }
  if (Array.isArray(data.stored)) {
    data.stored_count = data.stored.length;
    data.stored_sample = data.stored.slice(0, 5).map((item) => compactValue(item));
    delete data.stored;
  }
  if (data.error != null) data.error = truncateString(data.error, 1800);
  return {
    kind: String((report && report.kind) || 'report'),
    data: compactValue(data),
    ts: Number(report && report.ts) || Date.now(),
  };
}
function compactReports(reports) {
  if (!reports || typeof reports !== 'object' || Array.isArray(reports)) return undefined;
  const keys = Object.keys(reports).sort((a, b) => Number((reports[b] || {}).ts || 0) - Number((reports[a] || {}).ts || 0));
  const out = {};
  for (const key of keys.slice(0, SIGNAL_MAX_REPORTS)) {
    out[key] = compactReport(reports[key]);
  }
  return out;
}
function compactSignal(signal) {
  if (!signal || typeof signal !== 'object') return signal || null;
  const out = { ...signal };
  if (out.report && typeof out.report === 'object') out.report = compactReport(out.report);
  if (out.reports && typeof out.reports === 'object') {
    const reports = compactReports(out.reports);
    if (reports && Object.keys(reports).length) out.reports = reports;
    else delete out.reports;
  }
  return out;
}
function publicDevice(d) {
  const p = presence(d);
  return {
    id: d.id, label: d.label, pubkey: d.pubkey, mesh_ip: d.mesh_ip,
    endpoint: d.endpoint, last_seen: d.last_seen, signal: compactSignal(parseSignal(d)),
    enrolled_at: d.enrolled_at, online: p.online, presence: p,
  };
}
function validProjectName(name) {
  return /^[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}$/.test(String(name || ''));
}
function normalizeProjectManifest(raw) {
  const manifest = raw && typeof raw === 'object' ? raw : {};
  const name = String(manifest.name || manifest.project || '').trim();
  if (!validProjectName(name)) throw Object.assign(new Error('valid manifest.name required'), { statusCode: 400 });
  const state = manifest.state && typeof manifest.state === 'object' ? manifest.state : {};
  const driver = String(state.driver || 'none');
  if (!['none', 'postgres', 'sqlite', 'custom'].includes(driver)) {
    throw Object.assign(new Error('manifest.state.driver must be none, postgres, sqlite, or custom'), { statusCode: 400 });
  }
  const sync = manifest.sync && typeof manifest.sync === 'object' ? manifest.sync : {};
  const mode = String(sync.mode || (driver === 'none' ? 'none' : 'external'));
  if (!['none', 'external', 'postgres-wal', 'postgres-logical', 'litestream', 'custom'].includes(mode)) {
    throw Object.assign(new Error('manifest.sync.mode is not supported'), { statusCode: 400 });
  }
  return {
    ...manifest,
    name,
    state: { ...state, driver },
    sync: { ...sync, mode },
  };
}
function publicProjectRow(row) {
  const manifest = JSON.parse(row.manifest || '{}');
  const nodes = db.prepare('SELECT node, role, last_report, state, updated_at FROM mesh_project_nodes WHERE project = ? ORDER BY role, node').all(row.name)
    .map((n) => ({ ...n, state: n.state ? JSON.parse(n.state) : null }));
  const lease = db.prepare('SELECT holder, epoch, expires_at, updated_at FROM mesh_project_leases WHERE project = ?').get(row.name);
  const leaseLive = lease && Number(lease.expires_at || 0) > Date.now();
  return {
    name: row.name,
    active_node: row.active_node || '',
    epoch: Number(row.epoch || 0),
    registered_at: row.registered_at,
    updated_at: row.updated_at,
    manifest,
    nodes,
    lease: lease ? { ...lease, live: !!leaseLive } : null,
  };
}
function getProject(name) {
  return db.prepare('SELECT * FROM mesh_projects WHERE name = ?').get(name) || null;
}
function allProjects(name = '') {
  const rows = name
    ? db.prepare('SELECT * FROM mesh_projects WHERE name = ? ORDER BY name').all(name)
    : db.prepare('SELECT * FROM mesh_projects ORDER BY name').all();
  return rows.map(publicProjectRow);
}
function registerProject(manifest, nodes = [], activeNode = '') {
  const normalized = normalizeProjectManifest(manifest);
  const now = new Date().toISOString();
  const prior = getProject(normalized.name);
  const requestedActive = activeNode || normalized.active_node || (prior && prior.active_node) || '';
  db.prepare(`
    INSERT INTO mesh_projects (name, manifest, active_node, epoch, registered_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(name) DO UPDATE SET
      manifest = excluded.manifest,
      active_node = CASE WHEN excluded.active_node != '' THEN excluded.active_node ELSE mesh_projects.active_node END,
      updated_at = excluded.updated_at
  `).run(normalized.name, JSON.stringify(normalized), requestedActive, prior ? Number(prior.epoch || 0) : 0, prior ? prior.registered_at : now, now);
  const nodeSpecs = Array.isArray(nodes) && nodes.length
    ? nodes
    : Array.isArray(normalized.nodes) ? normalized.nodes : [];
  for (const n of nodeSpecs) {
    const node = String((n && (n.node || n.id)) || '').trim();
    if (!validProjectName(node) || !getDevice(node)) continue;
    const role = String((n && n.role) || (node === requestedActive ? 'primary' : 'standby')).slice(0, 40);
    db.prepare(`
      INSERT INTO mesh_project_nodes (project, node, role, updated_at)
      VALUES (?, ?, ?, ?)
      ON CONFLICT(project, node) DO UPDATE SET role = excluded.role, updated_at = excluded.updated_at
    `).run(normalized.name, node, role, now);
  }
  if (requestedActive && getDevice(requestedActive)) {
    db.prepare("UPDATE mesh_project_nodes SET role = 'standby', updated_at = ? WHERE project = ? AND node != ? AND role = 'primary'")
      .run(now, normalized.name, requestedActive);
    db.prepare(`
      INSERT INTO mesh_project_nodes (project, node, role, updated_at)
      VALUES (?, ?, 'primary', ?)
      ON CONFLICT(project, node) DO UPDATE SET role = 'primary', updated_at = excluded.updated_at
    `).run(normalized.name, requestedActive, now);
  }
  return publicProjectRow(getProject(normalized.name));
}
function promoteProject(project, node, force = false) {
  if (!validProjectName(project)) throw Object.assign(new Error('valid project required'), { statusCode: 400 });
  if (!validProjectName(node) || !getDevice(node)) throw Object.assign(new Error('valid enrolled node required'), { statusCode: 404 });
  const row = getProject(project);
  if (!row) throw Object.assign(new Error('project not found'), { statusCode: 404 });
  const dev = getDevice(node);
  if (!force && !online(dev)) throw Object.assign(new Error('target node is not online; use force to override'), { statusCode: 409 });
  const now = new Date().toISOString();
  const epoch = Number(row.epoch || 0) + 1;
  db.prepare('UPDATE mesh_projects SET active_node = ?, epoch = ?, updated_at = ? WHERE name = ?').run(node, epoch, now, project);
  db.prepare("UPDATE mesh_project_nodes SET role = 'standby', updated_at = ? WHERE project = ? AND node != ? AND role = 'primary'")
    .run(now, project, node);
  db.prepare(`
    INSERT INTO mesh_project_nodes (project, node, role, updated_at)
    VALUES (?, ?, 'primary', ?)
    ON CONFLICT(project, node) DO UPDATE SET role = 'primary', updated_at = excluded.updated_at
  `).run(project, node, now);
  db.prepare('DELETE FROM mesh_project_leases WHERE project = ?').run(project);
  return publicProjectRow(getProject(project));
}
function acquireProjectLease(project, holder, ttlSeconds = 60) {
  if (!validProjectName(project) || !validProjectName(holder)) {
    throw Object.assign(new Error('valid project and holder required'), { statusCode: 400 });
  }
  const row = getProject(project);
  if (!row) throw Object.assign(new Error('project not found'), { statusCode: 404 });
  if (row.active_node && row.active_node !== holder) {
    throw Object.assign(new Error(`project active on ${row.active_node}`), { statusCode: 409 });
  }
  const nowMs = Date.now();
  const ttl = Math.max(10, Math.min(3600, Number(ttlSeconds || 60)));
  const lease = db.prepare('SELECT holder, expires_at FROM mesh_project_leases WHERE project = ?').get(project);
  if (lease && Number(lease.expires_at || 0) > nowMs && lease.holder !== holder) {
    throw Object.assign(new Error(`lease held by ${lease.holder}`), { statusCode: 409 });
  }
  const expiresAt = nowMs + ttl * 1000;
  db.prepare(`
    INSERT INTO mesh_project_leases (project, holder, epoch, expires_at, updated_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(project) DO UPDATE SET
      holder = excluded.holder,
      epoch = excluded.epoch,
      expires_at = excluded.expires_at,
      updated_at = excluded.updated_at
  `).run(project, holder, Number(row.epoch || 0), expiresAt, new Date().toISOString());
  return { project, holder, epoch: Number(row.epoch || 0), expires_at: expiresAt, ttl_seconds: ttl };
}
function appendProjectEvent(project, node, eventId, event) {
  if (!validProjectName(project) || !validProjectName(node)) {
    throw Object.assign(new Error('valid project and node required'), { statusCode: 400 });
  }
  const lease = db.prepare('SELECT holder, expires_at FROM mesh_project_leases WHERE project = ?').get(project);
  if (!lease || lease.holder !== node || Number(lease.expires_at || 0) <= Date.now()) {
    throw Object.assign(new Error('live project lease required before appending events'), { statusCode: 409 });
  }
  const id = String(eventId || crypto.randomUUID()).slice(0, 120);
  const prior = db.prepare('SELECT seq, event_id FROM mesh_project_events WHERE project = ? AND event_id = ?').get(project, id);
  if (prior) return { project, seq: Number(prior.seq), event_id: prior.event_id, duplicate: true };
  const row = db.prepare('SELECT COALESCE(MAX(seq), 0) AS max_seq FROM mesh_project_events WHERE project = ?').get(project);
  const seq = Number(row && row.max_seq || 0) + 1;
  db.prepare('INSERT INTO mesh_project_events (project, seq, event_id, node, event, created_at) VALUES (?, ?, ?, ?, ?, ?)')
    .run(project, seq, id, node, JSON.stringify(event && typeof event === 'object' ? event : {}), new Date().toISOString());
  return { project, seq, event_id: id, duplicate: false };
}
function projectEvents(project, after = 0, limit = 1000) {
  if (!validProjectName(project)) throw Object.assign(new Error('valid project required'), { statusCode: 400 });
  const rows = db.prepare('SELECT seq, event_id, node, event, created_at FROM mesh_project_events WHERE project = ? AND seq > ? ORDER BY seq LIMIT ?')
    .all(project, Number(after || 0), Math.max(1, Math.min(1000, Number(limit || 1000))));
  return rows.map((r) => ({ ...r, event: JSON.parse(r.event || '{}') }));
}
function validCheckpointName(name) {
  return /^[a-zA-Z0-9._:-]{1,120}$/.test(String(name || ''));
}
function appendSyncPackets(project, checkpoint, sourceNode, packets) {
  if (!validProjectName(project) || !validCheckpointName(checkpoint) || !validProjectName(sourceNode)) {
    throw Object.assign(new Error('valid project, checkpoint, and source node required'), { statusCode: 400 });
  }
  const row = getProject(project);
  if (!row) throw Object.assign(new Error('project not found'), { statusCode: 404 });
  if (row.active_node && row.active_node !== sourceNode) {
    throw Object.assign(new Error(`project active on ${row.active_node}`), { statusCode: 409 });
  }
  const items = Array.isArray(packets) ? packets : [];
  const out = [];
  for (const packet of items) {
    if (!packet || typeof packet !== 'object') continue;
    const packetId = String(packet.id || packet.packet_id || crypto.createHash('sha256').update(JSON.stringify(packet)).digest('hex')).slice(0, 160);
    const prior = db.prepare('SELECT seq, packet_id FROM mesh_project_sync_packets WHERE project = ? AND checkpoint = ? AND packet_id = ?')
      .get(project, checkpoint, packetId);
    if (prior) {
      out.push({ seq: Number(prior.seq), packet_id: prior.packet_id, duplicate: true });
      continue;
    }
    const max = db.prepare('SELECT COALESCE(MAX(seq), 0) AS max_seq FROM mesh_project_sync_packets WHERE project = ? AND checkpoint = ?')
      .get(project, checkpoint);
    const seq = Number(max && max.max_seq || 0) + 1;
    db.prepare('INSERT INTO mesh_project_sync_packets (project, checkpoint, seq, packet_id, source_node, packet, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)')
      .run(project, checkpoint, seq, packetId, sourceNode, JSON.stringify(packet), new Date().toISOString());
    out.push({ seq, packet_id: packetId, duplicate: false });
  }
  return out;
}
function syncPackets(project, checkpoint, after = 0, limit = 1000) {
  if (!validProjectName(project) || !validCheckpointName(checkpoint)) {
    throw Object.assign(new Error('valid project and checkpoint required'), { statusCode: 400 });
  }
  const rows = db.prepare(`
    SELECT seq, packet_id, source_node, packet, created_at
    FROM mesh_project_sync_packets
    WHERE project = ? AND checkpoint = ? AND seq > ?
    ORDER BY seq LIMIT ?
  `).all(project, checkpoint, Number(after || 0), Math.max(1, Math.min(1000, Number(limit || 1000))));
  return rows.map((r) => ({ ...r, packet: JSON.parse(r.packet || '{}') }));
}
function recordSyncDelivery(project, checkpoint, packetId, targetNode, status, message = '') {
  if (!validProjectName(project) || !validCheckpointName(checkpoint) || !validProjectName(targetNode)) {
    throw Object.assign(new Error('valid project, checkpoint, and target node required'), { statusCode: 400 });
  }
  const state = String(status || '').slice(0, 40);
  if (!['applied', 'failed', 'skipped'].includes(state)) {
    throw Object.assign(new Error('status must be applied, failed, or skipped'), { statusCode: 400 });
  }
  const now = new Date().toISOString();
  db.prepare(`
    INSERT INTO mesh_project_sync_deliveries (project, checkpoint, packet_id, target_node, status, message, applied_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(project, checkpoint, packet_id, target_node) DO UPDATE SET
      status = excluded.status,
      message = excluded.message,
      applied_at = excluded.applied_at,
      updated_at = excluded.updated_at
  `).run(project, checkpoint, String(packetId || '').slice(0, 160), targetNode, state, String(message || '').slice(0, 4000), state === 'applied' ? now : null, now);
  if (state === 'failed') {
    notifyAlert('error', `【メッシュ同期エラー】${project}/${checkpoint}`,
      `対象: ${targetNode}\npacket: ${packetId}\n${String(message || '').slice(0, 1800)}`,
      `project-sync:${project}:${checkpoint}:${targetNode}:${packetId}`);
  }
  return { project, checkpoint, packet_id: packetId, target_node: targetNode, status: state };
}
function syncDeliveries(project, checkpoint) {
  return db.prepare(`
    SELECT packet_id, target_node, status, message, applied_at, updated_at
    FROM mesh_project_sync_deliveries
    WHERE project = ? AND checkpoint = ?
    ORDER BY updated_at DESC
  `).all(project, checkpoint);
}
function recordSyncRun(run) {
  const project = String(run.project || '');
  const checkpoint = String(run.checkpoint || '');
  if (!validProjectName(project) || !validCheckpointName(checkpoint)) {
    throw Object.assign(new Error('valid project and checkpoint required'), { statusCode: 400 });
  }
  const id = String(run.id || crypto.randomUUID()).slice(0, 120);
  const status = String(run.status || 'started').slice(0, 40);
  const now = new Date().toISOString();
  db.prepare(`
    INSERT INTO mesh_project_sync_runs (id, project, checkpoint, source_node, target_nodes, status, message, started_at, finished_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
      status = excluded.status,
      message = excluded.message,
      finished_at = excluded.finished_at
  `).run(
    id,
    project,
    checkpoint,
    String(run.source_node || '').slice(0, 80),
    JSON.stringify(Array.isArray(run.target_nodes) ? run.target_nodes : []),
    status,
    String(run.message || '').slice(0, 4000),
    String(run.started_at || now),
    run.finished_at ? String(run.finished_at) : (status === 'started' ? null : now),
  );
  if (status === 'failed') {
    notifyAlert('error', `【メッシュ同期実行失敗】${project}/${checkpoint}`,
      String(run.message || 'sync run failed').slice(0, 1800),
      `project-sync-run:${project}:${checkpoint}:${id}`);
  }
  return db.prepare('SELECT * FROM mesh_project_sync_runs WHERE id = ?').get(id);
}
function syncRuns(project = '', checkpoint = '', limit = 100) {
  const args = [];
  const where = [];
  if (project) { where.push('project = ?'); args.push(project); }
  if (checkpoint) { where.push('checkpoint = ?'); args.push(checkpoint); }
  args.push(Math.max(1, Math.min(500, Number(limit || 100))));
  return db.prepare(`
    SELECT * FROM mesh_project_sync_runs
    ${where.length ? 'WHERE ' + where.join(' AND ') : ''}
    ORDER BY COALESCE(finished_at, started_at) DESC
    LIMIT ?
  `).all(...args).map((r) => ({ ...r, target_nodes: r.target_nodes ? JSON.parse(r.target_nodes) : [] }));
}
function alertingConfig() {
  return {
    enabled: ALERTS_ENABLED,
    priority: ALERT_PRIORITY,
    offline_alert_ms: OFFLINE_ALERT_MS,
    reachability_alerts_enabled: MESH_REACHABILITY_ALERTS_ENABLED,
  };
}
function peersOf(id) {
  const links = db.prepare('SELECT src, dst FROM mesh_links WHERE src = ? OR dst = ?').all(id, id);
  const ids = new Set(), iInit = {}, peerInit = {};
  for (const l of links) {
    if (l.src === id) { ids.add(l.dst); iInit[l.dst] = true; }
    if (l.dst === id) { ids.add(l.src); peerInit[l.src] = true; }
  }
  if (!ids.size) return [];
  const me = getDevice(id);
  const myEndpointHost = String((me && me.endpoint) || '').split(':')[0];
  const idList = [...ids];
  const devs = db.prepare(`SELECT * FROM mesh_devices WHERE id IN (${idList.map(() => '?').join(',')})`).all(...idList);
  return devs.map((d) => {
    const sig = parseSignal(d) || {};
    const host = sig.lan_ip || (sig.claimed_by && sig.claimed_by.host);
    const port = endpointPort(d) || signalPort(d) || 51820;
    let endpoint = d.endpoint;
    const peerLanIp = cleanLanIp(host);
    if (peerLanIp && myEndpointHost && myEndpointHost === String(d.endpoint || '').split(':')[0]) {
      endpoint = `${host}:${port}`;
    }
    return {
      id: d.id, pubkey: d.pubkey, mesh_ip: d.mesh_ip, endpoint,
      online: online(d), i_can_initiate: !!iInit[d.id], peer_can_initiate: !!peerInit[d.id],
    };
  });
}

function nextIp() {
  const used = new Set(allDevices().map((d) => d.mesh_ip).filter(Boolean).map((ip) => Number(ip.split('.').pop())));
  let n = 1;
  while (used.has(n) || n === 254) n += 1;
  return `${NET}.${n}`;
}
function signalPort(d) {
  const s = parseSignal(d) || {};
  return Number(s.wg_port || (s.invite && s.invite.wg_port) || 0);
}
function endpointPort(d) {
  const m = String((d && d.endpoint) || '').match(/:(\d+)$/);
  return m ? Number(m[1]) : 0;
}
function nextPort() {
  const used = new Set(allDevices().flatMap((d) => [signalPort(d), endpointPort(d)]).filter(Boolean));
  let p = 51820;
  while (used.has(p)) p += 1;
  return p;
}

// 合言葉はヘッダーだけで受け取る。URLに書くと、途中のサーバーの記録に残る
const tokenOf = (req) => (req.headers.authorization || '').replace(/^Bearer /, '');
function sameSecret(a, b) {
  const h = (v) => crypto.createHash('sha256').update(String(v)).digest();
  return !!a && !!b && crypto.timingSafeEqual(h(a), h(b));
}
// 機械ごとの合言葉。その機械の登録（名前と公開鍵）から作るので、登録を消すか鍵を替えると、その場で使えなくなる
function deviceToken(d) {
  const mac = crypto.createHmac('sha256', BROKER_TOKEN).update(`${d.id}\n${d.pubkey}`).digest('base64url');
  return `d1.${d.id}.${mac}`;
}
// BROKER_TOKEN はハブの外へ出さない。機械は自分の合言葉で、自分としてだけ話せる
function agentAuth(req, id) {
  const token = tokenOf(req);
  if (!BROKER_TOKEN) return false;
  if (sameSecret(token, BROKER_TOKEN)) return true;
  const m = /^d1\.([a-zA-Z0-9._-]+)\.[a-zA-Z0-9_-]+$/.exec(token);
  const d = m && getDevice(m[1]);
  if (!d || !d.pubkey || String(d.pubkey).startsWith('pending:') || !sameSecret(token, deviceToken(d))) return false;
  return id === undefined || id === d.id;
}
const adminAuth = (req) => sameSecret(tokenOf(req), ADMIN_TOKEN);

function send(res, status, body) {
  const json = JSON.stringify(body);
  res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(json) });
  res.end(json);
}
function claimAlert(dedupeKey, windowMs = 10 * 60 * 1000) {
  const now = Date.now();
  const hit = db.prepare('SELECT last_sent FROM mesh_alert_dedupe WHERE key = ?').get(dedupeKey);
  if (hit && now - Number(hit.last_sent || 0) < windowMs) return false;
  db.prepare(`
    INSERT INTO mesh_alert_dedupe (key, last_sent) VALUES (?, ?)
    ON CONFLICT(key) DO UPDATE SET last_sent = excluded.last_sent
  `).run(dedupeKey, now);
  return true;
}
function releaseAlert(dedupeKey) {
  db.prepare('DELETE FROM mesh_alert_dedupe WHERE key = ?').run(dedupeKey);
}
async function notifyAlert(severity, title, text, key = '') {
  if (!ALERTS_ENABLED) return false;
  const dedupeKey = key || `${severity}:${title}:${text}`.slice(0, 240);
  if (!claimAlert(dedupeKey)) return true;
  if (await deliverAlert(severity, title, text)) return true;
  releaseAlert(dedupeKey);
  return false;
}
// Sends one alert without touching the dedupe table. notifyAlert claims first;
// /api/alert/relay is called by an agent that already claimed the key itself.
async function deliverAlert(severity, title, text) {
  if (!ALERTS_ENABLED) return false;
  const body = `${title}\n${text}`;
  for (const url of ALERT_WEBHOOKS) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), ALERT_TIMEOUT_MS);
    try {
      // Slack は text、Discord は content を読む
      const r = await fetch(url, {
        method: 'POST',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(/discord(app)?\.com/.test(url) ? { content: body.slice(0, 1900) } : { text: body }),
      });
      if (r.ok) { console.log(`alert delivered: ${title}`); return true; }
      console.error(`alert failed: HTTP ${r.status}`);
    } catch (e) {
      console.error('alert failed:', e && e.message ? e.message : e);
    } finally {
      clearTimeout(timeout);
    }
  }
  if (!ALERT_COMMAND) return false;
  return new Promise((resolve) => {
    const env = { ...process.env, BROKER_TOKEN: '', ADMIN_TOKEN: '', MESH_ALERT_SEVERITY: severity, MESH_ALERT_TITLE: title, MESH_ALERT_TEXT: text };
    execFile('/bin/sh', ['-c', ALERT_COMMAND], { env, timeout: 30000 }, (e) => {
      if (e) console.error('alert command failed:', e.message);
      resolve(!e);
    });
  });
}
function formatAge(ms) {
  if (ms == null || !Number.isFinite(Number(ms))) return '不明';
  const total = Math.max(0, Math.floor(Number(ms) / 1000));
  const min = Math.floor(total / 60);
  const sec = total % 60;
  if (min >= 60) return `${Math.floor(min / 60)}時間${min % 60}分`;
  return `${min}分${sec}秒`;
}
function deviceSummary(id) {
  const d = getDevice(id);
  const sig = parseSignal(d) || {};
  const actual = sig.actual || sig.claimed_by || {};
  const p = presence(d);
  return [
    `対象: ${id}`,
    actual.host ? `実機名: ${actual.host}` : '',
    d && d.mesh_ip ? `Mesh IP: ${d.mesh_ip}` : '',
    d && d.endpoint ? `Endpoint: ${d.endpoint}` : '',
    d && d.last_seen ? `最終ハートビート: ${d.last_seen}` : '最終ハートビート: 不明',
    `経過: ${formatAge(p.age_ms)}`,
  ].filter(Boolean).join('\n');
}
function presenceMessage(id, isOnline, source) {
  const title = isOnline ? `【メッシュ復旧】${id} がオンラインに戻りました` : `【メッシュ障害】${id} がオフラインです`;
  const body = `${deviceSummary(id)}\n検出元: ${source}\n確認: mesh status / mesh connect ${id}`;
  return { title, body };
}
async function notePresence(id, isOnline, source = 'broker') {
  const prior = db.prepare('SELECT online, changed_at, alerted_at FROM mesh_presence_state WHERE id = ?').get(id);
  const now = new Date().toISOString();
  const desired = isOnline ? 1 : 0;
  if (prior && Number(prior.online) === desired) {
    if (isOnline || prior.alerted_at) return;
    const lastTry = prior.changed_at ? new Date(prior.changed_at).getTime() : 0;
    if (Number.isFinite(lastTry) && Date.now() - lastTry < OFFLINE_ALERT_MS) return;
  }
  if (isOnline && (!prior || Number(prior.online) !== 0)) {
    db.prepare(`
      INSERT INTO mesh_presence_state (id, online, changed_at, alerted_at) VALUES (?, ?, ?, ?)
      ON CONFLICT(id) DO UPDATE SET online = excluded.online, changed_at = excluded.changed_at, alerted_at = NULL
    `).run(id, 1, now, null);
    return;
  }
  db.prepare(`
    INSERT INTO mesh_presence_state (id, online, changed_at, alerted_at) VALUES (?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET online = excluded.online, changed_at = excluded.changed_at, alerted_at = excluded.alerted_at
  `).run(id, isOnline ? 1 : 0, now, null);
  const msg = presenceMessage(id, isOnline, source);
  const severity = isOnline ? 'ok' : 'error';
  const delivered = await notifyAlert(severity, msg.title, msg.body, `mesh-presence:${id}:${isOnline ? 'online' : 'offline'}:${Math.floor(Date.now() / 600000)}`);
  db.prepare('UPDATE mesh_presence_state SET alerted_at = ? WHERE id = ?').run(delivered ? now : null, id);
}
function checkOfflineTransitions() {
  const now = Date.now();
  for (const d of allDevices()) {
    if (!d.last_seen) continue;
    const age = now - new Date(d.last_seen).getTime();
    if (age >= OFFLINE_ALERT_MS) {
      notePresence(d.id, false).catch((e) => console.error('presence notify failed:', e && e.message ? e.message : e));
    }
  }
}
function safeLogName(id) {
  return String(id || 'unknown').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 80) || 'unknown';
}
function rotateLog(file) {
  try {
    if (!fs.existsSync(file) || fs.statSync(file).size < LOG_MAX_BYTES) return;
    for (let i = LOG_MAX_FILES - 1; i >= 1; i -= 1) {
      const src = `${file}.${i}`;
      const dst = `${file}.${i + 1}`;
      if (fs.existsSync(src)) {
        if (i + 1 > LOG_MAX_FILES) fs.rmSync(src, { force: true });
        else fs.renameSync(src, dst);
      }
    }
    fs.renameSync(file, `${file}.1`);
  } catch (e) {
    console.error('log rotation failed:', e && e.message ? e.message : e);
  }
}
function appendMeshLogs(id, lines) {
  const file = path.join(LOG_DIR, `${safeLogName(id)}.jsonl`);
  const out = [];
  for (const line of Array.isArray(lines) ? lines : []) {
    if (!line || typeof line !== 'object') continue;
    const rec = {
      ts: String(line.ts || new Date().toISOString()).slice(0, 40),
      device: safeLogName(line.device || id),
      level: String(line.level || 'info').slice(0, 20),
      msg: String(line.msg || '').slice(0, 2000),
    };
    out.push(JSON.stringify(rec));
    // level is authoritative: agents downgrade transient blips (stun retries, a broker
    // call that failed while the resolver was restarting) to warn. Text-matching /failed/
    // here paged for those too. SECURITY stays text-matched so it escalates at any level.
    if (rec.level === 'error' || /(^|\b)SECURITY(\b|:)/i.test(rec.msg)) {
      notifyAlert('error', `【メッシュエラー】${rec.device}`, `対象: ${rec.device}\n内容: ${rec.msg}`, `log:${rec.device}:${crypto.createHash('sha256').update(rec.msg).digest('hex')}`);
    }
  }
  if (!out.length) return 0;
  rotateLog(file);
  fs.appendFileSync(file, out.join('\n') + '\n');
  rotateLog(file);
  return out.length;
}
function tailFile(file, limit) {
  try {
    const text = fs.readFileSync(file, 'utf8');
    return text.trim().split('\n').slice(-limit).filter(Boolean).map((line) => {
      try { return JSON.parse(line); } catch { return { raw: line }; }
    });
  } catch {
    return [];
  }
}
function readBody(req, max = BODY_MAX_BYTES) {
  return new Promise((resolve, reject) => {
    const parts = [];
    let size = 0;
    req.on('data', (c) => {
      size += c.length;
      if (size <= max) parts.push(c);
      else { parts.length = 0; reject(Object.assign(new Error('body too large'), { statusCode: 413 })); }
    });
    req.on('error', reject);
    req.on('end', () => {
      try { const body = JSON.parse(Buffer.concat(parts).toString('utf8') || '{}'); resolve(body && typeof body === 'object' ? body : {}); } catch { resolve({}); }
    });
  });
}
// 相手の機械で動く台本に入れる値。シェルが中身を命令として読まないように包む
const shq = (value) => "'" + String(value).split("'").join("'\\''") + "'";
function cleanBroker(url) {
  if (!/^https?:\/\/[a-zA-Z0-9.\-[\]:]+(\/[a-zA-Z0-9._~/-]*)?$/.test(url)) throw Object.assign(new Error('bad hub address'), { statusCode: 400 });
  return url;
}
function publicBase(req) {
  const host = req.headers['x-forwarded-host'] || req.headers.host;
  const proto = req.headers['x-forwarded-proto'] || (/^(127\.|localhost|\[::1\])/.test(host || '') ? 'http' : 'https');
  return cleanBroker(`${proto}://${host}${PUBLIC_PATH}`);
}
// 公開鍵は1行だけ。設定ファイルにそのまま入るので、ほかの文字は受け取らない
function cleanSshKey(key) {
  const value = String(key || '').trim();
  if (value && !/^(ssh|ecdsa|sk)-[a-zA-Z0-9@.-]+ [A-Za-z0-9+/=]+( [\w@.+ -]*)?$/.test(value)) throw Object.assign(new Error('bad ssh_pubkey'), { statusCode: 400 });
  return value;
}
function setupFrom(body) {
  const raw = body.setup && typeof body.setup === 'object' ? body.setup : {};
  const mode = String(body.setup_mode || raw.mode || 'basic').toLowerCase();
  if (!['basic', 'full'].includes(mode)) throw new Error('setup mode must be basic or full');
  const operator_user = String(body.operator_user || raw.operator_user || OPERATOR_USER);
  if ((mode === 'full' || operator_user) && !/^[a-zA-Z_][a-zA-Z0-9._-]{1,31}$/.test(operator_user)) throw new Error('valid operator_user required');
  // パスワードなしの管理者権限は、はっきり頼まれたときだけ
  const sudo_nopasswd = mode === 'full' && (body.sudo_nopasswd === true || raw.sudo_nopasswd === true);
  return { mode, operator_user, sudo_nopasswd };
}
function networkFrom(body) {
  const raw = body.network && typeof body.network === 'object' ? body.network : {};
  const ensure_upnp = body.ensure_upnp !== false && raw.ensure_upnp !== false;
  const upnp_interval = Math.max(300, Math.min(86400, Number(body.upnp_interval || raw.upnp_interval || 900)));
  return { ensure_upnp, upnp_interval };
}
function mimeFor(file) {
  if (file.endsWith('.json')) return 'application/json; charset=utf-8';
  if (file.endsWith('.py') || file === 'mesh') return 'text/x-python; charset=utf-8';
  if (file.endsWith('.sh')) return 'text/x-shellscript; charset=utf-8';
  return 'application/octet-stream';
}
function serveBootstrap(res, name) {
  if (!/^[a-zA-Z0-9._-]+$/.test(name)) return false;
  const file = path.join(BOOTSTRAP_DIR, name);
  if (!file.startsWith(BOOTSTRAP_DIR + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile()) return false;
  const data = fs.readFileSync(file);
  res.writeHead(200, {
    'Content-Type': mimeFor(name),
    'Cache-Control': name === 'manifest.json' ? 'no-cache' : 'public, max-age=60',
    'Content-Length': data.length,
  });
  res.end(data);
  return true;
}
function bootstrapScript({ id, invite, broker }) {
  const dev = getDevice(id);
  const inv = dev && parseSignal(dev) && parseSignal(dev).invite;
  if (!dev || !inv) throw Object.assign(new Error('invite not found'), { statusCode: 404 });
  if (new Date(inv.expires_at).getTime() < Date.now()) throw Object.assign(new Error('invite expired'), { statusCode: 410 });
  const hash = crypto.createHash('sha256').update(invite).digest('hex');
  if (!sameSecret(hash, inv.hash)) throw Object.assign(new Error('bad invite'), { statusCode: 403 });
  const setup = inv.setup || {};
  const operatorUser = /^[a-zA-Z_][a-zA-Z0-9._-]{1,31}$/.test(setup.operator_user || '') ? setup.operator_user : '';
  const setupMode = setup.mode === 'full' && operatorUser ? 'full' : 'basic';
  const sudoNopasswd = setupMode === 'full' && setup.sudo_nopasswd === true ? '1' : '0';
  return `#!/bin/bash
set -euo pipefail
DEVICE_ID=${shq(id)}
INVITE=${shq(invite)}
BROKER=${shq(cleanBroker(broker))}
SETUP_MODE=${shq(setupMode)}
OPERATOR_USER=${shq(operatorUser)}
SUDO_NOPASSWD=${shq(sudoNopasswd)}
PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

need_sudo() {
  if sudo -n true >/dev/null 2>&1; then return 0; fi
  echo "This onboarding needs local macOS administrator approval on this Mac."
  echo "Enter this Mac user's password when sudo asks for it. Do not send the password to anyone."
  sudo -v
}

target_home() {
  dscl . -read "/Users/$1" NFSHomeDirectory 2>/dev/null | awk '{print $2}'
}

ensure_operator_home_layout() {
  sudo mkdir -p "$TARGET_HOME/bin" "$TARGET_HOME/.ssh"
  sudo chown "$TARGET_USER":staff "$TARGET_HOME/bin" "$TARGET_HOME/.ssh"
  sudo chmod 755 "$TARGET_HOME/bin"
  sudo chmod 700 "$TARGET_HOME/.ssh"
}

ensure_full_setup() {
  need_sudo
  if ! dscl . -read "/Users/$OPERATOR_USER" >/dev/null 2>&1; then
    NEXT_UID="$(dscl . -list /Users UniqueID | awk '$2 >= 501 && $2 < 900 { if ($2 > m) m = $2 } END { print (m ? m + 1 : 502) }')"
    TEMP_PASS="$(openssl rand -hex 24)"
    echo "Creating operator account: $OPERATOR_USER"
    sudo sysadminctl -addUser "$OPERATOR_USER" -fullName "$OPERATOR_USER" -UID "$NEXT_UID" -shell /bin/zsh -password "$TEMP_PASS" -home "/Users/$OPERATOR_USER" -admin >/dev/null
  fi
  sudo dseditgroup -o edit -a "$OPERATOR_USER" -t user admin >/dev/null
  sudo createhomedir -c -u "$OPERATOR_USER" >/dev/null 2>&1 || true
  TARGET_HOME="$(target_home "$OPERATOR_USER")"
  if [ -z "$TARGET_HOME" ]; then TARGET_HOME="/Users/$OPERATOR_USER"; fi
  TARGET_USER="$OPERATOR_USER"
  sudo mkdir -p "$TARGET_HOME"
  sudo chown "$OPERATOR_USER":staff "$TARGET_HOME"
  ensure_operator_home_layout
  if [ "$SUDO_NOPASSWD" = "1" ]; then
    SUDOERS="/etc/sudoers.d/one-chat-mesh-$OPERATOR_USER"
    printf "%s ALL=(ALL) NOPASSWD: ALL\\n" "$OPERATOR_USER" | sudo tee "$SUDOERS" >/dev/null
    sudo chmod 440 "$SUDOERS"
    sudo visudo -cf "$SUDOERS" >/dev/null
  fi
}

if [ "$SETUP_MODE" = "full" ]; then
  echo "[1/9] full user/sudo setup"
  ensure_full_setup
  TARGET_USER="$OPERATOR_USER"
  TARGET_HOME="$(target_home "$TARGET_USER")"
  if [ -z "$TARGET_HOME" ]; then TARGET_HOME="/Users/$TARGET_USER"; fi
  ensure_operator_home_layout
else
  echo "[1/9] basic user setup"
  TARGET_USER="$(whoami | tr -cd 'A-Za-z0-9._-')"
  TARGET_HOME="$HOME"
  need_sudo
  ensure_operator_home_layout
fi
WGDIR="$TARGET_HOME/.wg-mesh"

echo "[2/9] tools"
if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew not found. Installing Homebrew first."
  need_sudo
  NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  if [ -x /opt/homebrew/bin/brew ]; then eval "$(/opt/homebrew/bin/brew shellenv)"; fi
  if [ -x /usr/local/bin/brew ]; then eval "$(/usr/local/bin/brew shellenv)"; fi
fi
if ! command -v wg >/dev/null 2>&1 || ! command -v wg-quick >/dev/null 2>&1; then
  brew install wireguard-tools wireguard-go
fi

echo "[3/9] keys"
sudo mkdir -p "$WGDIR"
sudo chown "$TARGET_USER":staff "$WGDIR"
sudo chmod 700 "$WGDIR"
if sudo test -s "$WGDIR/priv.key" && sudo test -s "$WGDIR/pub.key"; then
  PRIV="$(sudo cat "$WGDIR/priv.key")"
  PUB="$(sudo cat "$WGDIR/pub.key")"
else
  PRIV="$(wg genkey)"
  PUB="$(printf "%s" "$PRIV" | wg pubkey)"
  printf "%s\\n" "$PRIV" | sudo tee "$WGDIR/priv.key" >/dev/null
  printf "%s\\n" "$PUB" | sudo tee "$WGDIR/pub.key" >/dev/null
fi
sudo chown "$TARGET_USER":staff "$WGDIR/priv.key" "$WGDIR/pub.key"
sudo chmod 600 "$WGDIR/priv.key"

echo "[4/9] claim invite"
HOST_NAME="$(hostname | tr -cd 'A-Za-z0-9._-')"
detect_lan_ip() {
  DEFAULT_IFACE="$(route -n get default 2>/dev/null | awk '/interface:/{print $2; exit}')"
  if [ -n "$DEFAULT_IFACE" ]; then ipconfig getifaddr "$DEFAULT_IFACE" 2>/dev/null && return 0; fi
  for iface in en0 en1 en2 en3; do ipconfig getifaddr "$iface" 2>/dev/null && return 0; done
}
LAN_IP="$(detect_lan_ip | head -1 | tr -cd '0-9.')"
BODY="$(printf '{"id":"%s","invite":"%s","pubkey":"%s","user":"%s","host":"%s","broker_url":"%s","lan_ip":"%s"}' "$DEVICE_ID" "$INVITE" "$PUB" "$TARGET_USER" "$HOST_NAME" "$BROKER" "$LAN_IP")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
RESP_FILE="$WORK/claim-response.json"
ENV_FILE="$WORK/claim.env"
curl -fsSL -X POST "$BROKER/api/invite/claim" -H 'Content-Type: application/json' -d "$BODY" -o "$RESP_FILE"
/usr/bin/python3 - "$RESP_FILE" "$ENV_FILE" <<'PY'
import json, shlex, sys
with open(sys.argv[1]) as f:
    d = json.load(f)
if not d.get("ok"):
    raise SystemExit(str(d))
with open(sys.argv[2], "w") as f:
    for k in ("id", "mesh_ip", "broker_url", "broker_token", "ssh_pubkey", "wg_port", "ensure_upnp", "upnp_interval"):
        v = d.get(k, '')
        if isinstance(v, bool):
            v = 'true' if v else 'false'
        f.write(f"{k.upper()}={shlex.quote(str(v))}\\n")
PY
sudo install -m 600 -o "$TARGET_USER" -g staff "$RESP_FILE" "$WGDIR/claim-response.json"
sudo install -m 600 -o "$TARGET_USER" -g staff "$ENV_FILE" "$WGDIR/claim.env"
. "$ENV_FILE"
WG_PORT="\${WG_PORT:-51820}"
WG_MTU="\${WG_MTU:-1280}"
ENSURE_UPNP="\${ENSURE_UPNP:-true}"
UPNP_INTERVAL="\${UPNP_INTERVAL:-900}"

echo "[5/9] config"
sudo tee "$WGDIR/wgmm.conf" >/dev/null <<EOF
[Interface]
PrivateKey = $PRIV
Address = $MESH_IP/24
MTU = $WG_MTU
ListenPort = $WG_PORT
EOF
sudo chmod 600 "$WGDIR/wgmm.conf"
sudo tee "$WGDIR/agent.json" >/dev/null <<EOF
{
  "id": "$ID",
  "wg_port": $WG_PORT,
  "wg_conf": "$WGDIR/wgmm.conf",
  "my_wg_pubkey": "$PUB",
  "broker_url": "$BROKER_URL",
  "broker_token": "$BROKER_TOKEN",
  "ssh_pubkey": "$SSH_PUBKEY",
  "mesh_net": "${NET}.0/24",
  "offline_alert_ms": ${OFFLINE_ALERT_MS},
  "ensure_upnp": $ENSURE_UPNP,
  "upnp_interval": $UPNP_INTERVAL,
  "interval": 15,
  "update_interval": 300
}
EOF
sudo chmod 600 "$WGDIR/agent.json"
sudo chown "$TARGET_USER":staff "$WGDIR/wgmm.conf" "$WGDIR/agent.json"

echo "[6/9] agent"
curl -fsSL "$BROKER/bootstrap/wg-agent.py" -o "$WORK/wg-agent.py"
curl -fsSL "$BROKER/bootstrap/install.sh" -o "$WORK/install.sh"
curl -fsSL "$BROKER/bootstrap/uninstall.sh" -o "$WORK/uninstall.sh"
sudo install -m 700 -o "$TARGET_USER" -g staff "$WORK/wg-agent.py" "$WGDIR/wg-agent.py"
sudo install -m 755 -o "$TARGET_USER" -g staff "$WORK/install.sh" "$WGDIR/install.sh"
sudo install -m 755 -o "$TARGET_USER" -g staff "$WORK/uninstall.sh" "$WGDIR/uninstall.sh"
sudo -u "$TARGET_USER" mkdir -p "$TARGET_HOME/bin"
curl -fsSL "$BROKER/bootstrap/mesh" -o "$WORK/cli"
sudo install -m 755 -o "$TARGET_USER" -g staff "$WORK/cli" "$TARGET_HOME/bin/mesh"

echo "[7/9] ssh access"
echo "Turning on Remote Login (SSH) on this Mac and letting the inviting machine in. To undo everything: sudo bash $WGDIR/uninstall.sh"
sudo -u "$TARGET_USER" mkdir -p "$TARGET_HOME/.ssh"
sudo chmod 700 "$TARGET_HOME/.ssh"
if [ -n "$SSH_PUBKEY" ]; then
  sudo -u "$TARGET_USER" touch "$TARGET_HOME/.ssh/authorized_keys"
  if ! sudo grep -qxF "$SSH_PUBKEY" "$TARGET_HOME/.ssh/authorized_keys"; then
    printf "%s\\n" "$SSH_PUBKEY" | sudo tee -a "$TARGET_HOME/.ssh/authorized_keys" >/dev/null
  fi
  sudo chmod 600 "$TARGET_HOME/.ssh/authorized_keys"
  sudo chown -R "$TARGET_USER":staff "$TARGET_HOME/.ssh"
fi
sudo systemsetup -setremotelogin on >/dev/null 2>&1 || true

echo "[8/9] start mesh"
sudo env WG_INSTALL_USER="$TARGET_USER" bash "$WGDIR/install.sh"
echo "[9/9] validate mesh"
PLIST="/Library/LaunchDaemons/com.one-chat-kit.mesh.plist"
if ! sudo grep -q "$WGDIR/agent.json" "$PLIST" 2>/dev/null; then
  echo "WARNING: LaunchDaemon does not reference expected config: $WGDIR/agent.json"
fi
LISTEN_OK=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
  for iface in $(sudo wg show interfaces 2>/dev/null || true); do
    if [ "$(sudo wg show "$iface" listen-port 2>/dev/null || true)" = "$WG_PORT" ]; then
      LISTEN_OK=1
      break
    fi
  done
  [ "$LISTEN_OK" = "1" ] && break
  sleep 2
done
if [ "$LISTEN_OK" = "1" ]; then
  echo "WireGuard listen-port OK: $WG_PORT"
else
  echo "WARNING: WireGuard did not come up on expected port $WG_PORT yet. Check /var/log/wg-agent.log"
fi
if [ "$ENSURE_UPNP" = "true" ]; then
  echo "Router mapping policy: agent will assert UDP $WG_PORT -> this Mac every $UPNP_INTERVAL seconds"
fi
echo "DONE device=$ID user=$TARGET_USER mesh_ip=$MESH_IP setup=$SETUP_MODE sudo_nopasswd=$SUDO_NOPASSWD"
`;
}

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, 'http://x');
  const query = Object.fromEntries(u.searchParams);
  const p = u.pathname;

  try {
    if (p === '/api/health' && req.method === 'GET') return send(res, 200, { ok: true });

    if (p.startsWith('/bootstrap/') && req.method === 'GET') {
      if (serveBootstrap(res, decodeURIComponent(p.slice('/bootstrap/'.length)))) return;
      return send(res, 404, { error: 'not found' });
    }

    if (p.startsWith('/i/') && req.method === 'GET') {
      const parts = p.split('/').filter(Boolean);
      const id = parts.length >= 3 ? decodeURIComponent(parts[1]) : '';
      const invite = parts.length >= 3 ? decodeURIComponent(parts[2]) : '';
      if (!id || !invite) {
        res.writeHead(400, { 'Content-Type': 'text/plain; charset=utf-8' });
        return res.end('missing id/invite\n');
      }
      let text;
      try {
        text = bootstrapScript({ id, invite, broker: publicBase(req) });
      } catch (e) {
        res.writeHead(e.statusCode || 500, { 'Content-Type': 'text/plain; charset=utf-8' });
        return res.end(`${String((e && e.message) || e)}\n`);
      }
      res.writeHead(200, {
        'Content-Type': 'text/x-shellscript; charset=utf-8',
        'Cache-Control': 'no-store',
        'Content-Length': Buffer.byteLength(text),
      });
      return res.end(text);
    }

    if (p === '/api/bootstrap' && req.method === 'GET') {
      const id = String(query.id || '');
      const invite = String(query.invite || '');
      const requestedBroker = String(query.broker || '');
      const broker = requestedBroker.startsWith('https://') ? requestedBroker.replace(/\/+$/, '') : publicBase(req);
      if (!id || !invite) {
        res.writeHead(400, { 'Content-Type': 'text/plain; charset=utf-8' });
        return res.end('missing id/invite\n');
      }
      let text;
      try {
        text = bootstrapScript({ id, invite, broker });
      } catch (e) {
        res.writeHead(e.statusCode || 500, { 'Content-Type': 'text/plain; charset=utf-8' });
        return res.end(`${String((e && e.message) || e)}\n`);
      }
      res.writeHead(200, {
        'Content-Type': 'text/x-shellscript; charset=utf-8',
        'Cache-Control': 'no-store',
        'Content-Length': Buffer.byteLength(text),
      });
      return res.end(text);
    }

    if (p === '/api/register' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, endpoint, lan_ip, actual } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id) return send(res, 400, { error: 'id required' });
      const dev = getDevice(id);
      if (!dev) return send(res, 403, { error: 'device not enrolled' });
      if (dev.pubkey && String(dev.pubkey).startsWith('pending:')) return send(res, 403, { error: 'device pending invite claim' });
      if (endpoint && !ENDPOINT_RE.test(endpoint)) return send(res, 400, { error: 'bad endpoint' });
      return send(res, 200, { ok: true, me: updatePresence(id, endpoint, { lan_ip, actual }) });
    }

    if (p === '/api/peers' && req.method === 'GET') {
      if (!agentAuth(req, query.id)) return send(res, 401, { error: 'unauthorized' });
      if (!query.id) return send(res, 400, { error: 'id required' });
      return send(res, 200, { peers: peersOf(query.id), alerting: alertingConfig() });
    }

    if (p === '/api/alert/claim' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, key } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      const dedupeKey = String(key || '').slice(0, 240);
      if (!dedupeKey) return send(res, 400, { error: 'key required' });
      const claimed = claimAlert(dedupeKey);
      return send(res, 200, { ok: true, claimed });
    }

    // An agent may have no way out except this hub, so agents hand their alerts here. The agent has
    // already claimed the key.
    if (p === '/api/alert/relay' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, key, severity, title, text } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      const dev = id && getDevice(id);
      if (!dev) return send(res, 404, { error: 'device not found' });
      const dedupeKey = String(key || '').slice(0, 240);
      if (!dedupeKey || !title) return send(res, 400, { error: 'key and title required' });
      const sev = ['ok', 'info', 'warn', 'error'].includes(severity) ? severity : 'warn';
      const delivered = await deliverAlert(sev, String(title).slice(0, 200), String(text || '').slice(0, 3000));
      if (!delivered) return send(res, 502, { ok: false, error: 'no alert destination delivered' });
      console.log(`alert relayed for ${id}: ${String(title).slice(0, 120)}`);
      return send(res, 200, { ok: true, relayed: true });
    }

    if (p === '/api/alert/release' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, key } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      const dedupeKey = String(key || '').slice(0, 240);
      if (!dedupeKey) return send(res, 400, { error: 'key required' });
      releaseAlert(dedupeKey);
      return send(res, 200, { ok: true, released: true });
    }

    if (p === '/api/report' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, kind, data } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      const report = compactReport({
        kind: String(kind || 'report'),
        data: data && typeof data === 'object' ? data : {},
        ts: Date.now(),
      });
      const patch = { report };
      const requestId = report.data && report.data.request_id != null ? String(report.data.request_id) : '';
      if (requestId) {
        const sig = parseSignal(getDevice(id)) || {};
        const reports = sig.reports && typeof sig.reports === 'object' ? sig.reports : {};
        reports[requestId] = report;
        const keys = Object.keys(reports).sort((a, b) => Number(reports[b].ts || 0) - Number(reports[a].ts || 0));
        for (const key of keys.slice(SIGNAL_MAX_REPORTS)) delete reports[key];
        patch.reports = compactReports(reports);
      }
      mergeSignal(id, patch);
      if ((report.kind === 'project_sync' || report.kind === 'project_deploy') && report.data && report.data.ok === false) {
        const project = String(report.data.project || 'unknown');
        const checkpoint = report.data.checkpoint ? `/${report.data.checkpoint}` : '';
        const phase = report.data.phase ? ` phase=${report.data.phase}` : '';
        notifyAlert('error', `【メッシュプロジェクトエラー】${project}${checkpoint}`,
          `対象: ${id}${phase}\nrequest: ${requestId || 'none'}\n${String(report.data.error || 'unknown error').slice(0, 1800)}`,
          `project-report:${report.kind}:${project}:${checkpoint}:${id}:${requestId || Math.floor(Date.now() / 600000)}`);
      }
      return send(res, 200, { ok: true });
    }

    if (p === '/api/logs' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, lines } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      return send(res, 200, { ok: true, appended: appendMeshLogs(id, lines) });
    }

    if (p === '/api/signal' && req.method === 'GET') {
      if (!agentAuth(req, query.id)) return send(res, 401, { error: 'unauthorized' });
      if (!query.id) return send(res, 400, { error: 'id required' });
      const d = getDevice(query.id);
      if (!d) return send(res, 404, { error: 'not found' });
      const signal = compactSignal(d.signal ? JSON.parse(d.signal) : null);
      const oneShotActions = new Set(['connect', 'repair', 'deploy_user', 'update', 'diagnose', 'project_deploy', 'project_sync']);
      if (signal && oneShotActions.has(signal.action)) {
        const { action, from, repair, deploy_user, update, diagnose, project_deploy, project_sync, ts, restart, ...rest } = signal;
        setSignal(query.id, Object.keys(rest).length ? rest : null);
      }
      return send(res, 200, { signal });
    }

    if (p === '/api/connect' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { target, from } = await readBody(req);
      if (!target) return send(res, 400, { error: 'target required' });
      const t = getDevice(target);
      if (!t) return send(res, 404, { error: 'target not found' });
      const curSignal = parseSignal(t) || {};
      if (curSignal.action && curSignal.action !== 'connect') {
        mergeSignal(target, { connect_requested: { from: from || null, ts: Date.now() } });
      } else {
        mergeSignal(target, { action: 'connect', from: from || null, ts: Date.now() });
      }
      return send(res, 200, { ok: true, target, target_endpoint: t.endpoint, target_online: online(t) });
    }

    if (p === '/api/status' && req.method === 'GET') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const devs = allDevices();
      return send(res, 200, {
        alerting: alertingConfig(),
        devices: devs.map((d) => {
          const pstate = presence(d);
          return { id: d.id, label: d.label, mesh_ip: d.mesh_ip, endpoint: d.endpoint,
            online: pstate.online, presence: pstate, last_seen: d.last_seen, signal: compactSignal(parseSignal(d)) };
        }),
      });
    }

    if (p === '/api/project/lease' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, project, ttl_seconds } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      try {
        return send(res, 200, { ok: true, lease: acquireProjectLease(String(project || ''), String(id || ''), ttl_seconds) });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/project/report' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, project, state } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      if (!validProjectName(project)) return send(res, 400, { error: 'valid project required' });
      if (!getProject(project)) return send(res, 404, { error: 'project not found' });
      const now = new Date().toISOString();
      db.prepare(`
        INSERT INTO mesh_project_nodes (project, node, role, last_report, state, updated_at)
        VALUES (?, ?, 'standby', ?, ?, ?)
        ON CONFLICT(project, node) DO UPDATE SET
          last_report = excluded.last_report,
          state = excluded.state,
          updated_at = excluded.updated_at
      `).run(project, id, now, JSON.stringify(state && typeof state === 'object' ? state : {}), now);
      return send(res, 200, { ok: true });
    }

    if (p === '/api/project/events' && req.method === 'GET') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      try {
        return send(res, 200, {
          ok: true,
          project: String(query.project || ''),
          events: projectEvents(String(query.project || ''), Number(query.after || 0), Number(query.limit || 1000)),
        });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/project/events/append' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, project, event_id, event } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      try {
        return send(res, 200, { ok: true, appended: appendProjectEvent(String(project || ''), String(id || ''), event_id, event) });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/project/sync/packets' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, project, checkpoint, packets } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      try {
        return send(res, 200, {
          ok: true,
          stored: appendSyncPackets(String(project || ''), String(checkpoint || ''), String(id || ''), packets),
        });
      } catch (e) {
        notifyAlert('error', `【メッシュ同期クエリエラー】${project}/${checkpoint}`,
          `対象: ${id}\n${String((e && e.message) || e).slice(0, 1800)}`,
          `project-sync-query:${project}:${checkpoint}:${id}:${Math.floor(Date.now() / 600000)}`);
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/project/sync/packets' && req.method === 'GET') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      try {
        return send(res, 200, {
          ok: true,
          project: String(query.project || ''),
          checkpoint: String(query.checkpoint || ''),
          packets: syncPackets(String(query.project || ''), String(query.checkpoint || ''), Number(query.after || 0), Number(query.limit || 1000)),
        });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/project/sync/delivery' && req.method === 'POST') {
      if (!agentAuth(req)) return send(res, 401, { error: 'unauthorized' });
      const { id, project, checkpoint, packet_id, status, message } = await readBody(req);
      if (id && !agentAuth(req, id)) return send(res, 403, { error: 'not your device id' });
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      try {
        return send(res, 200, { ok: true, delivery: recordSyncDelivery(String(project || ''), String(checkpoint || ''), String(packet_id || ''), String(id || ''), status, message) });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/admin/devices' && req.method === 'GET') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      return send(res, 200, { devices: allDevices().map((d) => publicDevice(d)), links: allLinks() });
    }

    if (p === '/api/admin/projects' && req.method === 'GET') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      return send(res, 200, { ok: true, projects: allProjects(String(query.project || '')) });
    }

    if (p === '/api/admin/project/register' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const body = await readBody(req);
      try {
        const project = registerProject(body.manifest, body.nodes, String(body.active_node || ''));
        return send(res, 200, { ok: true, project });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/admin/project/promote' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const { project, node, force } = await readBody(req);
      try {
        return send(res, 200, { ok: true, project: promoteProject(String(project || ''), String(node || ''), !!force) });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/admin/project/deploy-signal' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const { project, node, request_id, execute } = await readBody(req);
      const row = getProject(String(project || ''));
      if (!row) return send(res, 404, { error: 'project not found' });
      if (!node || !getDevice(node)) return send(res, 404, { error: 'device not found' });
      const manifest = JSON.parse(row.manifest || '{}');
      mergeSignal(node, {
        action: 'project_deploy',
        project_deploy: {
          request_id: String(request_id || Date.now()),
          project: row.name,
          manifest,
          execute: !!execute,
        },
      });
      return send(res, 200, { ok: true, project: row.name, node });
    }

    if (p === '/api/admin/project/sync-signal' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const { project, checkpoint, node, phase, request_id, packets } = await readBody(req);
      const row = getProject(String(project || ''));
      if (!row) return send(res, 404, { error: 'project not found' });
      if (!node || !getDevice(node)) return send(res, 404, { error: 'device not found' });
      const manifest = JSON.parse(row.manifest || '{}');
      mergeSignal(node, {
        action: 'project_sync',
        project_sync: {
          request_id: String(request_id || Date.now()),
          project: row.name,
          checkpoint: String(checkpoint || ''),
          phase: String(phase || 'query'),
          manifest,
          packets: Array.isArray(packets) ? packets : [],
        },
      });
      return send(res, 200, { ok: true, project: row.name, node, checkpoint, phase });
    }

    if (p === '/api/admin/project/sync' && req.method === 'GET') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      try {
        return send(res, 200, {
          ok: true,
          project: String(query.project || ''),
          checkpoint: String(query.checkpoint || ''),
          packets: syncPackets(String(query.project || ''), String(query.checkpoint || ''), Number(query.after || 0), Number(query.limit || 1000)),
          deliveries: syncDeliveries(String(query.project || ''), String(query.checkpoint || '')),
        });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/admin/project/sync-runs' && req.method === 'GET') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      try {
        return send(res, 200, {
          ok: true,
          runs: syncRuns(String(query.project || ''), String(query.checkpoint || ''), Number(query.limit || 100)),
        });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/admin/project/sync-run' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      try {
        return send(res, 200, { ok: true, run: recordSyncRun(await readBody(req)) });
      } catch (e) {
        return send(res, e.statusCode || 500, { error: String((e && e.message) || e) });
      }
    }

    if (p === '/api/admin/enroll' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const body = await readBody(req);
      const { id, label, pubkey, mesh_ip, remove, wg_port } = body;
      if (!id) return send(res, 400, { error: 'id required' });
      if (remove) { removeDevice(id); return send(res, 200, { ok: true, removed: id }); }
      if (!ID_RE.test(id) || !WG_KEY_RE.test(pubkey || '') || !validPrivateIp(mesh_ip) || !String(mesh_ip).startsWith(`${NET}.`)) return send(res, 400, { error: 'valid id, pubkey and mesh_ip required' });
      const requestedPort = Number(wg_port || 0);
      const signal = {
        wg_port: requestedPort >= 1024 && requestedPort <= 65535 ? requestedPort : nextPort(),
        ...networkFrom(body),
      };
      const device = enrollDevice({ id, label, pubkey, mesh_ip, signal });
      return send(res, 200, { ok: true, device, device_token: deviceToken(device) });
    }

    if (p === '/api/admin/invite' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const body = await readBody(req);
      const { id, label, ttl_hours, ssh_pubkey, links, wg_port } = body;
      if (!id || !ID_RE.test(id)) return send(res, 400, { error: 'valid id required' });
      const existing = getDevice(id);
      if (existing && existing.pubkey && !String(existing.pubkey).startsWith('pending:')) {
        return send(res, 409, { error: 'device already enrolled' });
      }
      const setup = setupFrom(body);
      const network = networkFrom(body);
      const token = crypto.randomBytes(24).toString('base64url');
      const hash = crypto.createHash('sha256').update(token).digest('hex');
      const expires = new Date(Date.now() + Math.max(1, Number(ttl_hours || 24)) * 3600 * 1000).toISOString();
      const mesh_ip = existing && existing.mesh_ip ? existing.mesh_ip : nextIp();
      const requestedPort = Number(wg_port || 0);
      const port = requestedPort >= 1024 && requestedPort <= 65535 ? requestedPort : nextPort();
      const wantedLinks = Array.isArray(links) && links.length ? links : (ADMIN_DEVICE && ADMIN_DEVICE !== id ? [{ src: ADMIN_DEVICE, dst: id }] : []);
      if (RELAY_DEVICE && id !== RELAY_DEVICE && !wantedLinks.some((l) => l && l.src === id && l.dst === RELAY_DEVICE)) {
        wantedLinks.push({ src: id, dst: RELAY_DEVICE });
      }
      enrollDevice({
        id,
        label: label || id,
        pubkey: `pending:${hash.slice(0, 24)}`,
        mesh_ip,
        signal: { invite: { hash, expires_at: expires, ssh_pubkey: cleanSshKey(ssh_pubkey), links: wantedLinks, setup, network, wg_port: port } },
      });
      for (const l of wantedLinks) {
        if (l && l.src && l.dst) addLink(l.src, l.dst);
      }
      const base = publicBase(req);
      const bootstrap_path = `/api/bootstrap?id=${encodeURIComponent(id)}&invite=${encodeURIComponent(token)}`;
      return send(res, 200, {
        ok: true,
        id,
        mesh_ip,
        wg_port: port,
        network,
        expires_at: expires,
        invite: token,
        setup,
        bootstrap_path,
        command: `bash <(curl -fsSL '${base}${bootstrap_path}')`,
      });
    }

    if (p === '/api/admin/signal' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const { id, signal } = await readBody(req);
      if (!id || !getDevice(id)) return send(res, 404, { error: 'device not found' });
      if (!signal || typeof signal !== 'object') return send(res, 400, { error: 'signal object required' });
      mergeSignal(id, { ...signal, ts: Date.now() });
      return send(res, 200, { ok: true, id, signal: compactSignal(parseSignal(getDevice(id))) });
    }

    if (p === '/api/admin/presence-test' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const { id, online: isOnline, source } = await readBody(req);
      const devId = String(id || '').trim();
      if (!/^mesh-alert-drill-[a-zA-Z0-9._-]{2,48}$/.test(devId)) {
        return send(res, 400, { error: 'id must start with mesh-alert-drill-' });
      }
      if (!getDevice(devId)) return send(res, 404, { error: 'device not found' });
      await notePresence(devId, !!isOnline, String(source || 'drill').slice(0, 40));
      return send(res, 200, { ok: true, id: devId, online: !!isOnline });
    }

    if (p === '/api/admin/logs' && req.method === 'GET') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const limit = Math.max(1, Math.min(1000, Number(query.limit || 200)));
      const device = String(query.device || '').trim();
      if (device) {
        const file = path.join(LOG_DIR, `${safeLogName(device)}.jsonl`);
        return send(res, 200, { ok: true, device, lines: tailFile(file, limit) });
      }
      const files = fs.readdirSync(LOG_DIR).filter((f) => f.endsWith('.jsonl')).sort();
      return send(res, 200, { ok: true, files, devices: files.map((f) => f.replace(/\.jsonl$/, '')) });
    }

    if (p === '/api/invite/claim' && req.method === 'POST') {
      const { id, invite, pubkey, user, host, broker_url, lan_ip } = await readBody(req, 65536); // 鍵なしで届く所なので小さく
      if (!id || !invite || !WG_KEY_RE.test(pubkey || '')) return send(res, 400, { error: 'id, invite, valid pubkey required' });
      const dev = getDevice(id);
      const currentSignal = parseSignal(dev);
      const inv = currentSignal && currentSignal.invite;
      if (!dev) return send(res, 404, { error: 'invite not found' });
      if (dev.pubkey && !String(dev.pubkey).startsWith('pending:')) {
        // The answer holds this device's key, so a used invite gets nothing, whoever asks.
        return send(res, 409, { error: 'invite already claimed' });
      }
      if (!inv) return send(res, 404, { error: 'invite not found' });
      if (new Date(inv.expires_at).getTime() < Date.now()) return send(res, 410, { error: 'invite expired' });
      const hash = crypto.createHash('sha256').update(invite).digest('hex');
      if (!sameSecret(hash, inv.hash)) return send(res, 403, { error: 'bad invite' });
      const signal = {
        claimed_at: new Date().toISOString(),
        claimed_by: { user: String(user || '').slice(0, 80), host: String(host || '').slice(0, 120) },
        ssh_pubkey: inv.ssh_pubkey || '',
        wg_port: inv.wg_port || 51820,
        ensure_upnp: !inv.network || inv.network.ensure_upnp !== false,
        upnp_interval: Number((inv.network && inv.network.upnp_interval) || 900),
        setup: inv.setup || { mode: 'basic', operator_user: '', sudo_nopasswd: false },
      };
      const lanIp = cleanLanIp(lan_ip);
      if (lanIp) signal.lan_ip = lanIp;
      const device = updateDevice(id, { pubkey, signal });
      return send(res, 200, {
        ok: true,
        id,
        mesh_ip: dev.mesh_ip,
        broker_url: broker_url ? cleanBroker(String(broker_url)) : publicBase(req),
        broker_token: deviceToken(device),
        alerting: alertingConfig(),
        ssh_pubkey: inv.ssh_pubkey || '',
        wg_port: inv.wg_port || 51820,
        ensure_upnp: !inv.network || inv.network.ensure_upnp !== false,
        upnp_interval: Number((inv.network && inv.network.upnp_interval) || 900),
        network: {
          ensure_upnp: !inv.network || inv.network.ensure_upnp !== false,
          upnp_interval: Number((inv.network && inv.network.upnp_interval) || 900),
        },
        setup: inv.setup || { mode: 'basic', operator_user: '', sudo_nopasswd: false },
        device: publicDevice(device),
      });
    }

    if (p === '/api/admin/link' && req.method === 'POST') {
      if (!adminAuth(req)) return send(res, 401, { error: 'admin unauthorized' });
      const { src, dst, remove } = await readBody(req);
      if (!src || !dst) return send(res, 400, { error: 'src, dst required' });
      if (remove) { removeLink(src, dst); return send(res, 200, { ok: true, unlinked: [src, dst] }); }
      if (!getDevice(src) || !getDevice(dst)) return send(res, 404, { error: 'both devices must be enrolled first' });
      addLink(src, dst);
      return send(res, 200, { ok: true, linked: `${src} -> ${dst}` });
    }

    return send(res, 404, { error: 'not found' });
  } catch (e) {
    return send(res, (e && e.statusCode) || 500, { error: String((e && e.message) || e) });
  }
});

setInterval(checkOfflineTransitions, Math.max(15000, Math.floor(OFFLINE_ALERT_MS / 3))).unref();
server.listen(PORT, HOST, () => console.log(`mesh hub listening on ${HOST}:${PORT}`));
