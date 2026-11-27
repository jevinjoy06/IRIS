// Live feeds (live ingest) owner view: pure rules, no React, no network. Tested in test/liveview_ingest.test.mjs.
// Everything the hub sends is data, never markup: views render these strings as React text only.

export const STRICT_BADGE = 'Untrusted: read from a live video'
export const STRICT_NOTE = 'This text came out of a live video (a sign or caption can say anything). IRIS shows it to you but will not act on it; anything it asks for still needs your approval.'
export const KILL_TITLE = 'Let IRIS look at live feeds'
export const KILL_OFF = 'Off. IRIS will not download, look at, or watch any live feed.'
export const KILL_ON = 'On. The hub downloads a picture from a public feed only when you ask or while a watch you started is running. The provider can see this hub’s IP address, and the vision model runs on this PC. Pictures stay in memory for up to 2 minutes and are never saved.'
export const KILL_OFF_EFFECT = 'Switching this off stops every watch and clears every picture within 2 seconds.'
export const KILL_UNKNOWN = 'Unknown while the hub is unreachable. IRIS may or may not be looking; it cannot be switched from here until the link is back.'
export const NAME_MAX = 80
export const COND_MAX = 300
export const MAX_ALERTS_SHOWN = 20
export const MAX_FEEDS_SHOWN = 50
export const MAX_WATCHES_SHOWN = 10

// Cap a hub-supplied string for display. Keeps whole code points (no split surrogate pairs) and drops control chars.
export function clip(v, n = NAME_MAX) {
  const s = typeof v === 'string' ? v : v == null ? '' : String(v)
  // eslint-disable-next-line no-control-regex
  const clean = s.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, '')
  const cps = Array.from(clean)
  return cps.length > n ? `${cps.slice(0, n - 1).join('')}…` : clean
}

// Which side is down. 'link': this device cannot reach the hub (the hub machine may be fine). 'hub': the hub
// answered but this call failed. Never "off": an unreachable hub means the state is UNKNOWN.
export function sideDown({ connected, res }) {
  if (!connected || (res && /^Could not reach the hub/.test(res.error || ''))) return 'link'
  if (res && res.error) return 'hub'
  return null
}

export function normalizeWatch(w) {
  return {
    id: String(w.id).slice(0, 40),
    feedId: clip(w.feed_id, 80),
    feed: clip(w.feed || w.feed_id, NAME_MAX) || 'Unnamed feed',
    condition: clip(w.condition, COND_MAX),
    status: ['active', 'paused', 'done', 'stopped'].includes(w.status) ? w.status : 'stopped',
    pausedReason: clip(w.paused_reason, 160),
    until: Number.isFinite(w.until) ? w.until : 0,
    checks: Number.isFinite(w.checks) ? w.checks : 0,
    maxChecks: Number.isFinite(w.max_checks) ? w.max_checks : 0,
    alerts: Number.isFinite(w.alerts) ? w.alerts : 0,
  }
}

export function normalizeStatus(data) {
  const d = data && typeof data === 'object' ? data : {}
  return {
    enabled: d.enabled === true, // anything but a literal true is OFF (fail closed)
    reason: clip(d.reason, 200),
    ffmpeg: d.ffmpeg === true,
    active: Array.isArray(d.active) ? d.active.length : 0,
    watches: (Array.isArray(d.watches) ? d.watches : []).filter((w) => w && typeof w === 'object' && typeof w.id === 'string').map(normalizeWatch),
  }
}

export function normalizeFeeds(data) {
  const rows = Array.isArray(data?.feeds) ? data.feeds : []
  return rows.filter((r) => r && typeof r.id === 'string').slice(0, MAX_FEEDS_SHOWN).map((r) => ({
    id: String(r.id).slice(0, 80),
    name: clip(r.name) || 'Unnamed feed',
    place: clip(r.place),
    provider: clip(r.provider),
    frames: r.ingest === 'frames',
    reason: clip(r.reason, 160),
    watchAllowed: r.permission ? r.permission.watch !== false : true,
  }))
}

export function minutesLeft(until, nowMs = Date.now()) {
  if (!until) return null
  return Math.max(0, Math.ceil((until * 1000 - nowMs) / 60000))
}

// Alert cards the hub raised for watches (ids live-watch-<id>-<n>), newest first, capped. Pause cards end in -pause.
export function alertCards(feed) {
  const out = []
  for (const c of Array.isArray(feed) ? feed : []) {
    if (!c || typeof c.id !== 'string' || !c.id.startsWith('live-watch-')) continue
    out.push({ id: c.id, paused: c.id.endsWith('-pause'), title: clip(c.title, 60), body: clip(c.body, 400), at: c.receivedAt || 0 })
    if (out.length >= MAX_ALERTS_SHOWN) break
  }
  return out
}

// Plain wording for a failed call (the hub's own text is already owner-safe for 409).
export function createError(r) {
  if (!r) return 'That did not work.'
  if (r.status === 403) return 'This device is not allowed to change live feeds (it needs owner access).'
  if (r.status === 422) return 'That does not look right: describe what to wait for in a few words (up to 300 characters).'
  return clip(r.error, 300) || 'That did not work.'
}
