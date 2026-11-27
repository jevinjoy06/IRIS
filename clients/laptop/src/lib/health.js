// Pure logic for first-run / error states (kept free of React so node can test it).
//
// Inputs are plain data: the connection snapshot from the store, the normalized
// /api/models result, /api/google/status, and a count of replies that arrived
// without audio. Output is a priority-ordered list of issues, each with plain
// language, an optional command to run, and the actions the banner offers.

export const CLOSE = { AUTH: 4401, ORIGIN: 4403, RATE: 4429 }

// 'auth' | 'origin' | 'rate' | 'dropped' | 'unreachable'
export function classifyClose(code, { everConnected = false } = {}) {
  if (code === CLOSE.AUTH) return 'auth'
  if (code === CLOSE.ORIGIN) return 'origin'
  if (code === CLOSE.RATE) return 'rate'
  return everConnected ? 'dropped' : 'unreachable'
}

export function isLocalUrl(url) {
  try {
    const h = new URL(url).hostname
    return h === 'localhost' || h === '127.0.0.1' || h === '[::1]' || h === '::1'
  } catch {
    return false
  }
}

// Never show the token; the URL is safe (the token is not in it), but strip any
// stray ?token= that a browser-mode URL might carry.
export function displayUrl(url) {
  try {
    const u = new URL(url)
    u.searchParams.delete('token')
    return u.toString()
  } catch {
    return String(url || '')
  }
}

// One place for the "which thing is offline" wording. The link between THIS device (IRIS Client) and the hub is what
// breaks; the hub machine itself may be fine. Every screen that shows connection state builds on this.
export function nextStep(url) {
  return isLocalUrl(url)
    ? 'Start IRIS’s hub on this computer, then retry.'
    : 'Is Tailscale on for this device and the hub machine, and is the hub machine awake? Then retry. If the hub’s address changed, pair this device again.'
}

export function hubUnreachable(url) {
  const shown = displayUrl(url)
  return { title: 'This device can’t reach the hub', body: `Hub unreachable at ${shown}. ${nextStep(url)}` }
}

export const UNREACHABLE_RE = /^Could not reach the hub/

export function secondsUntil(retryAt, now = Date.now()) {
  if (!retryAt) return null
  return Math.max(0, Math.ceil((retryAt - now) / 1000))
}

// ---- connection --------------------------------------------------------------

// R4-04b: owner-facing text for each diagnosis (docs/plans/2026-11-20-design-review-r4.md 1.3). One sentence, one button,
// no file paths or commands. The same strings live in tests/fixtures/netdiag_cases.json (a test keeps them equal) and
// clients/laptop/netdiag.py.
export const CONNECTION_COPY = {
  'ts-missing': { title: 'Tailscale isn\u2019t installed on this laptop', body: 'IRIS uses it to reach your desktop privately.', button: 'Get Tailscale' },
  'ts-off': { title: 'Tailscale is off on this laptop', body: 'Turn it on from the icon near the clock. IRIS reconnects by itself.', button: 'Open Tailscale' },
  'ts-other-account': { title: 'This laptop is on a different Tailscale account', body: 'Sign in with the account you use on your desktop.', button: 'Details' },
  'hub-offline': { title: 'Your desktop is offline', body: 'Last seen {last_seen}. It may be asleep or turned off.', button: 'Retry' },
  'hub-not-running': { title: 'Your desktop is on, but IRIS isn\u2019t running there', body: 'Start IRIS on the desktop. If it keeps happening, it may be crashing: we\u2019ll show why once it\u2019s back.', button: 'Retry' },
  'hub-changed': { title: 'This isn\u2019t the hub you paired with', body: 'Someone else\u2019s computer, or your desktop was reinstalled. Nothing was sent.', button: 'Re-pair' },
  'device-removed': { title: 'This laptop was removed from IRIS', body: 'Pair it again from your desktop\u2019s Devices page.', button: 'Pair again' },
  'ollama-degraded': { title: 'IRIS is connected but can\u2019t think right now', body: 'The model runner on your desktop stopped answering. IRIS is restarting it.', button: '' },
  'safe-mode': { title: 'IRIS restarted in safe mode', body: 'Because: {reason}. Proactive features are off until you restart normally.', button: 'Restart normally' },
  relay: { title: '', body: 'Connected over Tailscale relay: a bit slower', button: '' },
}

// diag = { state, id, facts } from window.irisNet.diagnose(). Returns a banner issue, or null when the diagnosis has
// nothing to say (state 0) or is tooltip-only (state 10, see relayNote).
export function diagnosisIssue(diag, { retryAt = null } = {}, now = Date.now()) {
  if (!diag || !diag.id || diag.state < 1 || diag.state > 9) return null
  const c = CONNECTION_COPY[diag.id]
  if (!c) return null
  const facts = diag.facts || {}
  const body = c.body.replace('{last_seen}', facts.last_seen || 'a while ago').replace('{reason}', facts.reason || 'an unknown reason')
  const act = {
    'ts-missing': [{ id: 'link', label: c.button, href: 'https://tailscale.com/download' }],
    'ts-off': [{ id: 'open-tailscale', label: c.button }],
    'hub-offline': [{ id: 'retry', label: c.button }],
    'hub-not-running': [{ id: 'retry', label: c.button }],
    'hub-changed': [{ id: 'repair', label: c.button }],
    'device-removed': [{ id: 'repair', label: c.button }],
    'safe-mode': [{ id: 'rollback', label: c.button }],
  }[diag.id] || []
  return {
    id: `conn-${diag.id}`,
    level: diag.state === 8 || diag.state === 9 ? 'warn' : 'block',
    title: c.title,
    body,
    hint: null,
    actions: act,
    retryIn: secondsUntil(retryAt, now),
    diag: diag.id,
  }
}

// The status-dot tooltip for state 10 (no banner).
export function relayNote(diag) {
  return diag && diag.state === 10 ? CONNECTION_COPY.relay.body : null
}

// Legacy shared-token wording, without file paths (helpers only: OAuth devices are never told to edit files).
export const LEGACY_AUTH_COPY = {
  mismatch: 'The hub did not accept this app\u2019s saved secret, so it was probably changed on the desktop. Pair this device again, or ask whoever set IRIS up to refresh it.',
  missing: 'This app has no saved secret, but the hub requires one. Pair this device again from your desktop.',
}

export function connectionIssue({ connected, lastCloseCode, everConnected, url, retryAt, hasToken }, now = Date.now()) {
  const kind = lastCloseCode === CLOSE.AUTH || lastCloseCode === CLOSE.ORIGIN || lastCloseCode === CLOSE.RATE
    ? classifyClose(lastCloseCode)
    : connected
      ? null
      : classifyClose(lastCloseCode, { everConnected })
  if (!kind) return null
  const shown = displayUrl(url)
  const wait = secondsUntil(retryAt, now)
  const retry = { id: 'retry', label: 'Retry now' }

  if (kind === 'auth') {
    return {
      id: 'conn-auth',
      level: 'block',
      title: 'The hub didn’t recognize this device',
      body: hasToken ? LEGACY_AUTH_COPY.mismatch : LEGACY_AUTH_COPY.missing,
      hint: null,
      actions: [retry],
      retryIn: wait,
    }
  }
  if (kind === 'origin') {
    return {
      id: 'conn-origin',
      level: 'block',
      title: 'The hub refused this window’s origin',
      body: 'The hub only talks to the IRIS app and its own pages. If you opened IRIS from a custom address, ask whoever set IRIS up to allow it.',
      hint: null,
      actions: [retry],
      retryIn: wait,
    }
  }
  if (kind === 'rate') {
    return {
      id: 'conn-rate',
      level: 'warn',
      title: 'Too many connection attempts',
      body: 'The hub is pausing this device for a minute. It will reconnect on its own.',
      hint: null,
      actions: [retry],
      retryIn: wait,
    }
  }
  if (kind === 'dropped') {
    return {
      id: 'conn-dropped',
      level: 'warn',
      title: 'This device lost its connection to the hub',
      body: `Reconnecting to ${shown}. If the hub restarted, this clears in a few seconds. If it doesn’t, ${nextStep(url).charAt(0).toLowerCase()}${nextStep(url).slice(1)}`,
      hint: null,
      actions: [retry],
      retryIn: wait,
    }
  }
  const down = hubUnreachable(url)
  return {
    id: 'conn-down',
    level: 'block',
    title: down.title,
    body: down.body,
    hint: isLocalUrl(url) ? 'npm run hub' : 'npm run doctor',
    actions: [retry],
    retryIn: wait,
  }
}

// ---- Ollama stall guard (hub /status ollama.status === 'degraded') ------------------

// `o` is lib/status.js ollamaHealth(). Shown while the hub says Ollama is stalled or degraded.
export function ollamaStallIssue(o) {
  if (!o || o.level !== 'degraded') return []
  return [
    {
      id: 'ollama-degraded',
      level: 'block',
      title: o.label,
      body: `${o.detail ? `${o.detail}. ` : ''}Replies will be slow or fail until Ollama answers again. ${o.fix ? 'The hub says: ' + o.fix : ''}`.trim(),
      hint: '',
      actions: [],
      dismissible: false,
    },
  ]
}

// ---- hub up, dependencies not ----------------------------------------------------

const REQUIRED_ROLES = ['fast', 'agent']

// `models` is the output of lib/models.js normalize().
export function modelIssues(models) {
  if (!models) return []
  if (!models.reachable) {
    return [
      {
        id: 'ollama-down',
        level: 'block',
        title: 'The hub is running, but Ollama isn’t',
        body: 'IRIS thinks with local models served by Ollama. Until it is running, replies cannot be generated.',
        hint: 'ollama serve',
        actions: [],
      },
    ]
  }
  const missing = []
  const fallback = []
  for (const r of models.roles) {
    if (!REQUIRED_ROLES.includes(r.role) || r.inherited || !r.primary) continue
    const have = r.chain.filter((c) => c.installed)
    if (have.length === 0) missing.push(r)
    else if (!r.chain[0].installed) fallback.push({ role: r.role, primary: r.primary, using: have[0].name })
  }
  const out = []
  if (missing.length) {
    const first = missing[0]
    out.push({
      id: 'model-missing',
      level: 'block',
      title: missing.length === 1 ? 'A language model is missing' : 'Language models are missing',
      body: `${missing.map((r) => `${r.primary} (${r.role})`).join(', ')} ${missing.length === 1 ? 'isn’t' : 'aren’t'} installed in Ollama.`,
      hint: `ollama pull ${first.primary}`,
      actions: [],
    })
  }
  if (fallback.length) {
    const f = fallback[0]
    out.push({
      id: `model-fallback-${f.primary}`,
      level: 'info',
      title: `Using ${f.using} for the ${f.role} role`,
      body: `${f.primary} isn’t installed, so IRIS falls back to a smaller model. Answers may be less reliable.`,
      hint: `ollama pull ${f.primary}`,
      actions: [],
      dismissible: true,
    })
  }
  return out
}

// A banner button that opens the Connections screen (HealthBanner routes `goto`). Commands stay in the `hint` disclosure.
const CONNECTIONS_ACTION = (label) => ({ id: 'goto', label, view: 'connections' })

// `google` is GET /api/google/status: { configured, authorized, enabled }.
export function googleIssue(google) {
  if (!google || typeof google !== 'object') return null
  if (google.configured && !google.authorized) {
    return {
      id: 'google-expired',
      level: 'warn',
      title: 'Google needs you to sign in again',
      body: 'Calendar and email are paused. Google sign-ins expire after a while.',
      hint: 'python scripts/google_auth.py',
      actions: [CONNECTIONS_ACTION('Sign in to Google')],
      dismissible: true,
    }
  }
  if (!google.configured) {
    return {
      id: 'google-off',
      level: 'info',
      title: 'Google isn’t connected',
      body: 'Optional: connect your calendar and email (read-only) so IRIS can brief you.',
      hint: 'python scripts/google_auth.py',
      actions: [CONNECTIONS_ACTION('Connect Google: open Connections')],
      dismissible: true,
    }
  }
  return null
}

export const VOICE_SILENT_TURNS = 2

export function voiceIssue(silentTurns) {
  if (!(silentTurns >= VOICE_SILENT_TURNS)) return null
  return {
    id: 'voice-off',
    level: 'info',
    title: 'Replies are text only',
    body: 'The hub sent no audio for your last replies, so its voice model is probably missing. IRIS works fine without it.',
    hint: 'npm run doctor',
    actions: [],
    dismissible: true,
  }
}

// ---- assembly --------------------------------------------------------------------

const RANK = { block: 0, warn: 1, info: 2 }

export function healthIssues({ conn, models, google, silentTurns, dismissed = [], ollama = null, diag = null }, now = Date.now()) {
  const list = []
  // R4-04: a diagnosis (Tailscale off, desktop offline, ...) replaces the generic "can't reach the hub" banner.
  const d = diag && conn && diag.state >= 1 && diag.state <= 7 ? diagnosisIssue(diag, conn, now) : null
  const c = d || connectionIssue(conn, now)
  if (c) list.push(c)
  // The hub-side checks are meaningless (and would be stale) while we cannot reach the hub.
  if (!c || c.level === 'warn' && conn.connected) {
    list.push(...ollamaStallIssue(ollama))
    list.push(...modelIssues(models))
    const g = googleIssue(google)
    if (g) list.push(g)
    const v = voiceIssue(silentTurns)
    if (v) list.push(v)
  }
  return list
    .filter((i) => !(i.dismissible && dismissed.includes(i.id)))
    .sort((a, b) => RANK[a.level] - RANK[b.level])
}

// ---- compact notices (b10 finding 11) ---------------------------------------------------------------------------
// Pairing, hub-key, sign-in and safe-mode issues (every `conn-*` id plus `safe-mode`) are never folded away: they stay on
// screen, only drawn smaller. Everything else (models, Google, voice, the model runner) folds into ONE summary line that
// the owner can expand or dismiss for this session.
export const isSecurityIssue = (i) => /^(conn-|safe-mode$)/.test(String(i?.id ?? ''))

/** `{keep, fold}`: issues that always show vs. issues the summary line may hide. Order is kept. */
export function splitNotices(issues) {
  const list = Array.isArray(issues) ? issues : []
  return { keep: list.filter(isSecurityIssue), fold: list.filter((i) => !isSecurityIssue(i)) }
}

/** One line for the folded notices: "2 notices: Models missing, Google not connected". */
export function noticeSummary(fold) {
  const titles = (fold || []).map((i) => String(i.title || '').trim()).filter(Boolean)
  if (!titles.length) return ''
  const head = `${titles.length} ${titles.length === 1 ? 'notice' : 'notices'}`
  return titles.length === 1 ? titles[0] : `${head}: ${titles.join(', ')}`
}

const SESSION_KEY = 'iris.health.sessionHidden'
/** Ids the owner dismissed for this session (sessionStorage, so a restart brings them back). */
export function loadSessionHidden(storage) {
  try {
    const v = JSON.parse(storage?.getItem(SESSION_KEY) || '[]')
    return Array.isArray(v) ? v.filter((x) => typeof x === 'string') : []
  } catch {
    return []
  }
}
export function saveSessionHidden(storage, ids) {
  try {
    storage?.setItem(SESSION_KEY, JSON.stringify([...new Set(ids)].slice(-50)))
  } catch {
    /* storage unavailable: the notices just come back next render */
  }
}

// ---- dismissal persistence ---------------------------------------------------------

const KEY = 'iris.health.dismissed'

export function loadDismissed(storage) {
  try {
    const v = JSON.parse(storage?.getItem(KEY) || '[]')
    return Array.isArray(v) ? v.filter((x) => typeof x === 'string') : []
  } catch {
    return []
  }
}

export function saveDismissed(storage, ids) {
  try {
    storage?.setItem(KEY, JSON.stringify([...new Set(ids)].slice(-50)))
  } catch {
    /* storage unavailable: dismissal just lasts for this session */
  }
}

// ---- r7 offline wording: name the side that is down --------------------------------------------------------------
// The five links in check order; the first broken one wins. Copy is the owner-facing table from the r7 doc (3.8).
export const CHAIN = ['This device', 'Private network', 'Desktop', 'IRIS', 'Thinking']

export const OFFLINE_ROWS = {
  device: { link: 0, title: 'This laptop is offline', body: 'Connect to Wi-Fi. IRIS reconnects by itself.', button: null },
  network: { link: 1, title: 'Tailscale is off on this laptop', body: 'Turn it on from the icon near the clock.', button: 'Open Tailscale' },
  wrong_account: { link: 1, title: 'This laptop is on a different Tailscale account', body: 'Sign in with the account you use on your desktop.', button: 'Details' },
  desktop: { link: 2, title: 'Your desktop is offline', body: 'It may be asleep or turned off.', button: 'Try again' },
  iris: { link: 3, title: 'Your desktop is on, but IRIS isn’t running there', body: 'Start IRIS on the desktop. If it keeps happening we’ll show why once it’s back.', button: 'Try again' },
  not_hub: { link: 2, title: 'This isn’t the hub you paired with', body: 'Nothing was sent.', button: 'Re-pair' },
  removed: { link: 0, title: 'This laptop was removed from IRIS', body: 'Pair it again from your desktop.', button: 'Pair again' },
  thinking: { link: 4, title: 'IRIS is connected but can’t think right now', body: 'The model runner stopped answering. IRIS is restarting it. Timers and alarms still work.', button: null },
  safe_mode: { link: 3, title: 'IRIS restarted in safe mode', body: 'Proactive features are off until you restart normally.', button: 'Restart normally' },
  account: { link: null, title: 'Google needs you to sign in again', body: 'Calendar and Gmail are paused until you do. Nothing else is affected.', button: 'Sign in to Google' },
}

/** One offline row for `key` (unknown keys fall back to the desktop row). `vars`: { lastSeen: '2 hours ago', reason: '...' }. */
export function offlineRow(key, vars = {}) {
  const row = OFFLINE_ROWS[key] || OFFLINE_ROWS.desktop
  let body = row.body
  if (key === 'desktop' && vars.lastSeen) body = `Last seen ${vars.lastSeen}. ${body}`
  if (key === 'safe_mode' && vars.reason) body = `Because: ${vars.reason}. ${body}`
  return { key: OFFLINE_ROWS[key] ? key : 'desktop', title: row.title, body, button: row.button, chain: chainFor(row.link) }
}

/** The chain with the broken link marked; `link` null (an account, not a link) leaves every link ok. */
export function chainFor(link) {
  return CHAIN.map((label, i) => ({ label, state: link == null ? 'ok' : i < link ? 'ok' : i === link ? 'broken' : 'unknown' }))
}

/** Which offline row a banner connection issue means, when nothing finer is known. `online` = navigator.onLine. */
export function offlineKeyFor(issueId, online = true) {
  if (online === false) return 'device'
  if (issueId === 'conn-down' || issueId === 'conn-dropped') return 'desktop'
  return null
}
