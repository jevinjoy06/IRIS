// Presentation logic for the Connections view. Pure functions (unit-tested without React).
// Wire contract: hub/connectors manifest + base (Manifest.to_public, ConnectStart.to_public) and the
// /api/connectors REST surface; every field is read defensively so an older or newer hub never crashes the UI.

// Strictness order of a tool's policy. A manifest can only be tightened from the UI, never loosened.
export const RISK_ORDER = ['auto', 'ask', 'never']

export const STATUS = {
  connected: { label: 'Connected', tone: 'ok' },
  degraded: { label: 'Connected, slow', tone: 'warn' },
  connecting: { label: 'Connecting', tone: 'info' },
  needs_reconnect: { label: 'Needs reconnect', tone: 'warn' },
  not_connected: { label: 'Not connected', tone: 'plain' },
  disabled: { label: 'Disabled', tone: 'plain' },
  blocked: { label: 'Blocked by local-only mode', tone: 'fail' },
}

// Hub connection states (hub/connectors/base.py) and common aliases -> the UI status.
const STATE_TO_STATUS = {
  healthy: 'connected', connected: 'connected', ok: 'connected', expiring_soon: 'connected',
  degraded: 'degraded', connecting: 'connecting', needs_reconnect: 'needs_reconnect',
  disconnected: 'not_connected', not_connected: 'not_connected',
  disabled: 'disabled', blocked: 'blocked', local_only: 'blocked',
}

export function statusOf(raw) {
  const state = String(raw?.state ?? raw?.status ?? '').toLowerCase()
  if (raw?.blocked === true) return 'blocked'
  if (raw?.enabled === false && STATE_TO_STATUS[state] !== 'blocked') return 'disabled'
  return STATE_TO_STATUS[state] || (raw?.connected ? 'connected' : 'not_connected')
}

export function statusMeta(status) {
  return STATUS[status] || STATUS.not_connected
}

// Display order: the five connectors this build is about first, anything else after.
const ORDER = ['google', 'microsoft', 'github', 'mcp', 'web']
const orderOf = (c) => {
  const i = ORDER.findIndex((k) => c.id.toLowerCase().startsWith(k) || c.provider.toLowerCase() === k)
  return i < 0 ? ORDER.length : i
}

// The hub reports times as unix seconds; the UI works in milliseconds.
const toMs = (v) => (typeof v === 'number' && v > 0 ? (v < 1e12 ? v * 1000 : v) : typeof v === 'string' && Date.parse(v) ? Date.parse(v) : null)
const str = (v) => (typeof v === 'string' ? v : v == null ? '' : String(v))

// One capability. The hub (Registry.describe) reports manifest capabilities plus the lists `capabilities_granted`
// (read granted) and `write_capabilities` (write granted); a hub that also reports per-capability `read` / `write` /
// `write_granted` booleans wins. `writeGranted` false means turning write on needs a new consent.
function normCapability(c, granted, writers) {
  const name = str(c.name)
  const hasWrite = Array.isArray(c.write_scopes) ? c.write_scopes.length > 0 : c.has_write === true || c.write !== undefined
  const write = hasWrite && (typeof c.write === 'boolean' ? c.write : writers.has(name))
  return {
    name,
    label: str(c.label) || name,
    hasWrite,
    read: typeof c.read === 'boolean' ? c.read : granted ? granted.has(name) : true,
    write,
    writeGranted: hasWrite && (typeof c.write_granted === 'boolean' ? c.write_granted : write),
  }
}

export function normalizeTool(t) {
  const cap = t?.cap === 'write' ? 'write' : 'read'
  const risk = RISK_ORDER.includes(t?.risk) ? t.risk : cap === 'write' ? 'ask' : 'ask' // unknown fails closed
  return { name: str(t?.name), cap, risk, capability: str(t?.capability), description: str(t?.description) }
}

export function normalizeConnector(raw) {
  const id = str(raw?.id)
  const egressRaw = raw?.egress || {}
  const cls = str(egressRaw.class ?? egressRaw.cls) || 'cloud'
  const grantedList = Array.isArray(raw?.capabilities_granted) ? new Set(raw.capabilities_granted.map(str)) : null
  const writers = new Set(Array.isArray(raw?.write_capabilities) ? raw.write_capabilities.map(str) : [])
  const caps = (Array.isArray(raw?.capabilities) ? raw.capabilities : []).filter((c) => c && typeof c === 'object').map((c) => normCapability(c, grantedList, writers))
  const status = statusOf(raw)
  const tools = (Array.isArray(raw?.tools) ? raw.tools : []).map(normalizeTool).filter((t) => t.name)
  return {
    id,
    name: str(raw?.name) || id,
    provider: str(raw?.provider) || id,
    auth: str(raw?.auth) || 'none',
    status,
    enabled: raw?.enabled !== false,
    account: str(raw?.account),
    egress: { cls, disclosure: str(egressRaw.disclosure), text: str(raw?.egress_text), local: cls === 'local' },
    blockedReason: str(raw?.blocked_reason),
    capabilities: caps,
    tools,
    lastError: str(raw?.last_error ?? raw?.health?.last_error ?? raw?.error),
    hint: str(raw?.fix_hint ?? raw?.hint),
    lastOk: toMs(raw?.health?.last_ok ?? raw?.last_ok ?? raw?.last_sync),
    errorCode: str(raw?.error_code),
    expiresInDays: Number.isFinite(raw?.expires_in_days) ? raw.expires_in_days : null,
    writeScopesAvailable: caps.some((c) => c.hasWrite),
  }
}

export function normalizeConnectors(data) {
  const list = Array.isArray(data) ? data : Array.isArray(data?.connectors) ? data.connectors : []
  const connectors = list.filter((c) => c && typeof c === 'object' && c.id).map(normalizeConnector)
  connectors.sort((a, b) => orderOf(a) - orderOf(b))
  return { localOnly: data?.local_only === true || data?.local_only_mode === true, connectors }
}

// "Read-only" = no capability may write.
export function isReadOnly(conn) {
  return conn.capabilities.filter((c) => c.hasWrite).every((c) => !c.write)
}

export function writeCapabilities(conn) {
  return conn.capabilities.filter((c) => c.hasWrite)
}

// The egress disclosure in plain words. The model-stays-local sentence is the honest half of the promise.
export function egressText(conn) {
  if (conn.egress.text) return conn.egress.text.replace(/\s+/g, ' ').trim()
  if (conn.egress.local) return 'Stays on your machine. Nothing is sent anywhere.'
  const d = conn.egress.disclosure.replace(/\s+/g, ' ').trim()
  return `${d || 'Requests go to this service.'} IRIS's own model runs locally on your hub, so your conversations and memory are not sent to it.`
}

// Options a tool's policy may be changed to: the same or stricter. Loosening happens only through autonomy grants.
export function stricterOptions(risk) {
  const i = RISK_ORDER.indexOf(risk)
  return RISK_ORDER.slice(i < 0 ? 1 : i)
}

export function riskLabel(risk) {
  return risk === 'auto' ? 'auto' : risk === 'never' ? 'never' : 'asks'
}

export function riskTone(risk) {
  return risk === 'auto' ? 'info' : risk === 'never' ? 'plain' : 'warn'
}

// What a connector needs the user to do, in one line. null when nothing is wrong.
export function needsAttention(conn) {
  if (conn.status === 'needs_reconnect') return conn.lastError || 'Sign in again to keep it working.'
  if (conn.status === 'degraded') return conn.lastError || 'Responding slowly. IRIS will keep retrying.'
  if (conn.status === 'connected' && conn.expiresInDays != null && conn.expiresInDays <= 2) {
    return `The sign-in expires in ${Math.max(conn.expiresInDays, 0)} day${conn.expiresInDays === 1 ? '' : 's'}. Reconnect to renew it.`
  }
  return null
}

// Local-only mode: what stops, derived from the connectors the hub reports (cloud ones that are in use).
export function localOnlyImpact(connectors) {
  return connectors.filter((c) => !c.egress.local && c.status !== 'not_connected' && c.status !== 'disabled').map((c) => c.name)
}

// Settings summary line counts.
export function summarize(connectors) {
  const n = (s) => connectors.filter((c) => c.status === s).length
  return { total: connectors.length, connected: n('connected') + n('degraded'), attention: n('needs_reconnect') + n('degraded'), blocked: n('blocked') }
}

// ---- connect flow -------------------------------------------------------------------------------

export const FLOW_ERRORS = {
  consent_required: {
    title: 'Permission was not granted',
    body: 'The consent screen closed without approving the access IRIS asked for. Nothing was connected.',
    fix: 'Try again and press Allow on every item on the consent screen.',
  },
  admin_approval_required: {
    title: 'Your administrator has to approve this',
    body: 'Your organisation requires an admin to approve apps before they can read your account.',
    fix: 'Ask your administrator to approve IRIS, or use a personal account. Then try again.',
  },
  expired: {
    title: 'That sign-in timed out',
    body: 'The code or link was not used in time and has expired.',
    fix: 'Start again to get a fresh one.',
  },
  denied: {
    title: 'The sign-in was declined',
    body: 'Access was denied on the provider\'s page, so nothing was connected.',
    fix: 'If that was a mistake, start again.',
  },
  state_mismatch: {
    title: 'That link does not belong to this sign-in',
    body: 'It came from a different or older attempt, so IRIS refused it.',
    fix: 'Start again and paste the address from the new attempt.',
  },
  unreachable: {
    title: 'IRIS could not reach the provider',
    body: 'The hub could not contact the service. Your account was not changed.',
    fix: 'Check the hub\'s internet connection and try again.',
  },
  blocked: {
    title: 'Local-only mode is on',
    body: 'This connector sends data to a cloud service, so it is blocked while local-only mode is on.',
    fix: 'Turn local-only mode off first if you want to connect it.',
  },
}

const ERROR_ALIASES = {
  access_denied: 'denied', user_denied: 'denied', authorization_declined: 'denied', declined: 'denied',
  expired_token: 'expired', timeout: 'expired', device_code_expired: 'expired',
  consent_denied: 'consent_required', interaction_required: 'consent_required', consent: 'consent_required',
  admin_consent_required: 'admin_approval_required', admin_required: 'admin_approval_required',
  invalid_state: 'state_mismatch', bad_state: 'state_mismatch',
  local_only: 'blocked', blocked_by_local_only: 'blocked',
}

export function flowError(code, message = '') {
  const key = ERROR_ALIASES[String(code || '').toLowerCase()] || String(code || '').toLowerCase()
  const known = FLOW_ERRORS[key]
  if (known) return { code: key, ...known }
  return {
    code: key || 'error',
    title: 'Could not connect',
    body: message || 'The hub reported a problem and did not say why.',
    fix: 'Try again. If it keeps failing, look at the Log.',
  }
}

// POST /connect/start (ConnectStart.to_public) -> what the dialog shows.
export function normalizeStart(data) {
  const flow = ['device', 'loopback', 'paste_url', 'api_key', 'none'].includes(data?.flow) ? data.flow : 'none'
  return {
    flow,
    state: str(data?.state),
    url: str(data?.url),
    userCode: str(data?.user_code),
    message: str(data?.message),
    expiresIn: Number.isFinite(data?.expires_in) ? data.expires_in : 0,
    interval: Math.max(1, Number.isFinite(data?.interval) ? data.interval : 5),
  }
}

// POST /connect/finish response -> 'done' | 'pending' | { error: {code,title,body,fix} }.
// The hub reports failures as { error: "plain message" } or { error: { code, message } } (or a bare code).
// Known codes map directly; a plain message is matched by what it says so the right explanation shows.
export function inferCode(message) {
  const m = String(message || '').toLowerCase()
  if (/admin/.test(m) && /(approv|consent)/.test(m)) return 'admin_approval_required'
  if (/expired|timed out/.test(m)) return 'expired'
  if (/(denied|declin|cancel)/.test(m)) return 'denied'
  if (/consent|permission|not granted/.test(m)) return 'consent_required'
  if (/state/.test(m) && /(mismatch|does not match|invalid)/.test(m)) return 'state_mismatch'
  if (/local-only|local only/.test(m)) return 'blocked'
  return ''
}

export function flowOutcome(res) {
  const d = res?.data || {}
  const err = d.error && typeof d.error === 'object' ? d.error : null
  const text = err?.message ?? (typeof d.error === 'string' && !/^[a-z_]+$/.test(d.error) ? d.error : d.message)
  const bare = typeof d.error === 'string' && /^[a-z_]+$/.test(d.error) ? d.error : ''
  const code = err?.code ?? (bare || d.error_code || d.code || inferCode(text))
  if (res?.ok) {
    if (d.status === 'pending' || d.pending === true) return 'pending'
    if (code && d.connected !== true) return { error: flowError(code, text) }
    if (d.connected === false && d.state === 'connecting') return 'pending'
    if (d.connected === false) return { error: flowError('error', text || 'The service did not confirm the connection.') }
    return 'done'
  }
  if (res?.status === 202 || d.status === 'pending' || d.pending === true) return 'pending'
  if (code) return { error: flowError(code, text) }
  if (res?.status === 0) return { error: flowError('unreachable', res.error) }
  if (res?.status === 409) return { error: flowError('blocked') }
  return { error: flowError('error', res?.error || '') }
}

export function formatCountdown(sec) {
  const s = Math.max(0, Math.floor(sec))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

// Paste-back: the browser lands on a dead http://127.0.0.1:<port>/... page; the user copies that address.
export function validatePastedUrl(text, expectedState = '') {
  const raw = String(text ?? '').trim()
  if (!raw) return { ok: false, reason: 'Paste the address from the browser\'s address bar.' }
  let u
  try {
    u = new URL(raw)
  } catch {
    return { ok: false, reason: 'That does not look like a web address. Copy the whole line, starting with http.' }
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return { ok: false, reason: 'That is not a web address. Copy the whole line, starting with http.' }
  const loop = ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname)
  if (!loop) return { ok: false, reason: 'Paste the address of the page that failed to load (it starts with http://127.0.0.1 or http://localhost), not the consent page.' }
  const err = u.searchParams.get('error')
  if (err) return { ok: true, error: err, url: raw }
  if (!u.searchParams.get('code')) return { ok: false, reason: 'That address has no sign-in code in it. Make sure you copied it after pressing Allow.' }
  const state = u.searchParams.get('state')
  if (expectedState && state !== expectedState) return { ok: false, reason: 'That address is from a different sign-in attempt. Start again and paste the new one.', code: 'state_mismatch' }
  return { ok: true, url: raw }
}

// ---- audit --------------------------------------------------------------------------------------

export function normalizeAudit(data) {
  const list = Array.isArray(data) ? data : Array.isArray(data?.entries) ? data.entries : Array.isArray(data?.items) ? data.items : []
  return list
    .filter((e) => e && typeof e === 'object')
    .map((e) => ({
      ts: toMs(e.ts ?? e.at),
      connector: str(e.connector),
      tool: str(e.tool),
      cap: e.cap === 'write' ? 'write' : 'read',
      decision: str(e.decision || e.outcome || 'allow').toLowerCase(),
      actor: str(e.actor),
      detail: str(e.detail),
    }))
}

export function decisionTone(d) {
  return d === 'deny' || d === 'denied' || d === 'error' ? 'fail' : d === 'ask' || d === 'approved' ? 'warn' : 'plain'
}
