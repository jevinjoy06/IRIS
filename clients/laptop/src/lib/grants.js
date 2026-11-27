// Plain-language facts about a device grant for Settings -> Devices & access. Pure (no React, no network): unit-tested.
export const STALE_DAYS = 30

const PHONE = /iphone|ipad|ios|android|pixel|galaxy|phone|tablet/i

// What this row IS: 'this computer' (the Command Center on the hub machine / the device you are using), 'agent' (a
// device agent), 'phone' (installed web app or a phone/tablet), otherwise 'laptop' (a desktop or laptop app).
export function grantLabel(g) {
  if (!g) return 'device'
  if (g.current || /command center/i.test(g.name || '')) return 'this computer'
  if (g.kind === 'agent') return 'agent'
  if (g.kind === 'web' || PHONE.test(`${g.platform || ''} ${g.name || ''}`)) return 'phone'
  return 'laptop'
}

// 'active' | 'unused' (never connected after pairing) | 'stale' (not seen for STALE_DAYS) | 'expired' (refresh token lapsed)
export function grantState(g, now = Date.now() / 1000) {
  if (g.expires && g.expires <= now) return 'expired'
  if (!g.last_seen || g.last_seen - g.created < 2) return 'unused'
  if (now - g.last_seen > STALE_DAYS * 86400) return 'stale'
  return 'active'
}

export function splitGrants(grants, now = Date.now() / 1000) {
  const active = []
  const idle = []
  for (const g of grants || []) (grantState(g, now) === 'active' || g.current || g.live ? active : idle).push(g)
  return { active, idle }
}

export function ago(sec, now = Date.now() / 1000) {
  if (!sec) return 'never'
  const d = Math.max(0, now - sec)
  if (d < 90) return 'just now'
  if (d < 5400) return `${Math.round(d / 60)} min ago`
  if (d < 129600) return `${Math.round(d / 3600)} h ago`
  return `${Math.round(d / 86400)} d ago`
}

// Dates in Devices & access are the owner's LOCAL calendar day (not UTC: a pairing at 20:42 local is still "today"). `timeZone`
// is only for tests; the default is the device's own zone.
export function day(sec, timeZone) {
  if (!sec) return '-'
  try {
    const parts = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit', ...(timeZone ? { timeZone } : {}) }).formatToParts(new Date(sec * 1000))
    const get = (t) => parts.find((p) => p.type === t)?.value
    return `${get('year')}-${get('month')}-${get('day')}`
  } catch {
    return new Date(sec * 1000).toISOString().slice(0, 10)
  }
}

// "CST" / "GMT-5": names the zone the dates are in, shown once under the list.
export function tzHint(at = new Date(), timeZone) {
  try {
    return new Intl.DateTimeFormat('en-US', { timeZoneName: 'short', ...(timeZone ? { timeZone } : {}) }).formatToParts(at).find((p) => p.type === 'timeZoneName')?.value || ''
  } catch {
    return ''
  }
}
