// Logic for the About view (R2-13 U2). Pure; mirrors hub/version.py check_compat and the /api/version payload.

const parse = (v) => {
  const m = /^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?/.exec(String(v || ''))
  return m ? [m[1], m[2] || 0, m[3] || 0].map(Number) : [0, 0, 0]
}
const cmp = (a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]
const PROTOCOL = 1

// { level: 'ok'|'warn'|'error'|'unknown', message } for this app against what the hub reports (/api/version).
export function skew(clientVersion, hub) {
  if (!hub || !hub.version) return { level: 'unknown', message: 'The hub did not report a version.' }
  if (hub.protocol !== undefined && hub.protocol !== PROTOCOL) return { level: 'error', message: `This app speaks protocol ${PROTOCOL} and the hub speaks ${hub.protocol}. Update the older side.` }
  const c = parse(clientVersion)
  if (hub.min_client_version && cmp(c, parse(hub.min_client_version)) < 0) return { level: 'error', message: `This app (${clientVersion}) is older than the hub needs (${hub.min_client_version}). Update the app.` }
  const h = parse(hub.version)
  if (c[0] !== h[0]) return { level: 'error', message: `Major versions differ (app ${clientVersion}, hub ${hub.version}). Update the older side.` }
  if (c[1] !== h[1]) return { level: 'warn', message: `The app (${clientVersion}) and hub (${hub.version}) differ; updating the older one is recommended.` }
  return { level: 'ok', message: 'The app and hub versions match.' }
}

// CHANGELOG.md -> [{ version, items: [text] }]. "## x.y.z" starts a release, "- item" adds to it; everything else is ignored.
export function parseChangelog(raw, { maxReleases = 5, maxItems = 12 } = {}) {
  const out = []
  for (const line of String(raw || '').split(/\r?\n/)) {
    const h = /^##\s+(.+?)\s*$/.exec(line)
    if (h) {
      out.push({ version: h[1].slice(0, 40), items: [] })
      continue
    }
    const b = /^\s*[-*]\s+(.+?)\s*$/.exec(line)
    if (b && out.length && out[out.length - 1].items.length < maxItems) out[out.length - 1].items.push(b[1].slice(0, 300))
  }
  return out.filter((r) => r.items.length).slice(0, maxReleases)
}

// Whether to offer the rollback button and, when not, why in plain words.
export function rollbackState(v) {
  if (!v || typeof v !== 'object') return { can: false, why: 'The hub did not answer.' }
  const snaps = Array.isArray(v.lkg) ? v.lkg : []
  if (v.rollback?.pending) return { can: false, why: 'A rollback is already waiting for the hub supervisor.' }
  if (!snaps.some((s) => s && s.id === 'lkg')) return { can: false, why: 'There is no last-known-good copy yet. One is saved after a day without a crash.' }
  if (!v.supervised) return { can: false, why: 'The hub is not running under its supervisor. Stop it and run: iris-hub rollback' }
  return { can: true, why: '' }
}

// "Saved 2 days ago" from epoch seconds.
export function savedText(created, nowMs = Date.now()) {
  const t = Number(created)
  if (!Number.isFinite(t) || t <= 0) return 'saved at an unknown time'
  const s = Math.max(0, Math.round(nowMs / 1000 - t))
  if (s < 3600) return 'saved under an hour ago'
  if (s < 86400) return `saved ${Math.floor(s / 3600)} h ago`
  return `saved ${Math.floor(s / 86400)} d ago`
}

// One line for the last rollback outcome (runtime/rollback.result.json); the shape is the supervisor's, so be forgiving.
export function resultText(r) {
  if (!r || typeof r !== 'object') return ''
  const what = r.ok === true || r.status === 'ok' ? 'The last rollback finished.' : 'The last rollback did not finish.'
  const why = typeof r.error === 'string' && r.error ? ` ${r.error.slice(0, 200)}` : ''
  return what + why
}

export const updateText = (u) => {
  if (!u || typeof u !== 'object') return 'Update status is not available here.'
  const map = {
    disabled: `Automatic updates are off${u.reason ? `: ${u.reason}` : ''}.`,
    idle: 'You are up to date as far as IRIS knows.',
    checking: 'Checking for updates…',
    available: `Version ${u.version || 'new'} is available.`,
    downloaded: `Version ${u.version || 'new'} is ready and installs when you quit IRIS.`,
    error: 'The last update check failed.',
  }
  return map[u.state] || 'Update status is not available here.'
}

// Update channel in plain words. Preview builds carry a suffix such as 1.1.0-rc.2; everything else is the normal channel.
export function channelOf(version) {
  return /^\s*v?\d+(\.\d+){0,2}-[0-9A-Za-z]/.test(String(version || '')) ? 'preview' : 'stable'
}
export const channelText = (version) => (channelOf(version) === 'preview'
  ? 'Preview: you get early builds that may still have rough edges.'
  : 'Normal: you get finished releases only.')

// This device's tie to the hub. `identity` is the hub's public answer ({ hub_id, words }) or null when it could not be
// read; `pinnedId` is the hub this device was paired with (config), or null for an older pairing that never recorded it.
export function pairingState(identity, pinnedId) {
  const words = Array.isArray(identity?.words) ? identity.words.filter((w) => typeof w === 'string' && w).slice(0, 4) : []
  if (!identity || !identity.hub_id) return { level: 'unknown', words, text: 'The hub did not show its safety words. Check that it is running.' }
  if (pinnedId && pinnedId !== identity.hub_id) return { level: 'error', words, text: 'This is not the hub this device was paired with. Do not approve anything until you know why.' }
  if (!pinnedId) return { level: 'warn', words, text: 'This device did not record which hub it was paired with. Pair it again to lock it to this hub.' }
  return { level: 'ok', words, text: 'This device is paired with this hub. The words below match what the hub shows under Devices.' }
}

/** The visible line for the safety words, so they are never a row of unexplained words. */
export const safetyWordsLine = (words) => (Array.isArray(words) && words.length ? `Safety words: ${words.join(' · ')}` : '')

export const labsLine = (labs) => (!labs || labs.known === false ? 'This hub has no Labs switch.' : labs.enabled ? 'On: unfinished features are shown.' : 'Off: only finished features are shown.')

// Plain-text summary for "Copy diagnostics". Facts about versions and state only: no addresses, keys, names or messages.
export function diagnosticsText({ appVersion, hub, compat, update, labs, pairing, nowIso = new Date().toISOString() } = {}) {
  return [
    'IRIS diagnostics summary',
    `Made: ${nowIso}`,
    `IRIS Client: ${appVersion || 'unknown'} (${channelOf(appVersion) === 'preview' ? 'preview' : 'normal'} channel)`,
    `Hub: ${hub?.version || 'not reachable'}`,
    `Versions agree: ${compat?.level === 'ok' ? 'yes' : compat?.message || 'unknown'}`,
    `Updates: ${updateText(update)}`,
    `Labs: ${labsLine(labs)}`,
    `Pairing: ${pairing?.level || 'unknown'}${pairing?.words?.length ? ` (safety words: ${pairing.words.join(' ')})` : ''}`,
    'For a full file with the hub log, use Create diagnostics file in Help. It holds no passwords or conversations.',
  ].join('\n')
}
