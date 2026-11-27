// Cross-device handoff offers (R2-01 H3). Pure logic: turn the hub's `handoff_offer` frame into what the card shows,
// keep the list of open offers, and build the two answers. The hub sends no file paths (name / size / hash only),
// and everything shown here is plain text rendered by React; links show their host so a look-alike path is visible.
// Nothing moves until the owner presses Accept: the hub only then sends the items to this device's agent.

export const MAX_OFFERS = 3
const MAX_ITEMS = 8
const str = (v, n) => String(v ?? '').slice(0, n)

export function humanSize(n) {
  const b = Number(n)
  if (!Number.isFinite(b) || b < 0) return ''
  if (b < 1024) return `${Math.round(b)} B`
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(b < 10240 ? 1 : 0)} KB`
  return `${(b / (1024 * 1024)).toFixed(1)} MB`
}

function hostOf(url) {
  try {
    const u = new URL(String(url))
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
    return u.host + (u.pathname && u.pathname !== '/' ? u.pathname.slice(0, 40) : '')
  } catch {
    return null
  }
}

function itemView(a) {
  if (!a || typeof a !== 'object') return null
  if (a.kind === 'url') {
    const label = hostOf(a.value)
    return label ? { kind: 'url', label: str(label, 80), detail: 'Link' } : null
  }
  if (a.kind === 'app') return a.value ? { kind: 'app', label: str(a.value, 40), detail: 'App' } : null
  if (a.kind === 'file') return a.name ? { kind: 'file', label: str(a.name, 120), detail: `File ${humanSize(a.size)}`.trim() } : null
  return null
}

// null when the frame is not a usable offer.
export function offerView(frame) {
  if (!frame || typeof frame !== 'object' || typeof frame.id !== 'string' || !frame.id) return null
  const items = (Array.isArray(frame.artifacts) ? frame.artifacts : []).slice(0, MAX_ITEMS).map(itemView).filter(Boolean)
  if (!items.length) return null
  const expires = Number(frame.expires)
  return { id: str(frame.id, 64), from: str(frame.from, 60), expires: Number.isFinite(expires) ? expires : 0, items }
}

export const secondsLeft = (offer, nowMs = Date.now()) => Math.max(0, Math.floor(offer.expires - nowMs / 1000))
export const isExpired = (offer, nowMs = Date.now()) => offer.expires > 0 && secondsLeft(offer, nowMs) === 0

export function countdown(offer, nowMs = Date.now()) {
  const s = secondsLeft(offer, nowMs)
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

// The newest MAX_OFFERS offers, one per id; expired offers drop out.
export function addOffer(list, frame, nowMs = Date.now()) {
  const o = offerView(frame)
  if (!o || isExpired(o, nowMs)) return list
  return [o, ...list.filter((x) => x.id !== o.id)].slice(0, MAX_OFFERS)
}

export const pruneOffers = (list, nowMs = Date.now()) => list.filter((o) => !isExpired(o, nowMs))
export const dropOffer = (list, id) => list.filter((o) => o.id !== id)

export function answerFrame(id, accept) {
  return { type: accept ? 'handoff_accept' : 'handoff_decline', id: String(id) }
}

export function summary(offer) {
  const n = offer.items.length
  const from = offer.from ? ` from ${offer.from}` : ''
  return `Continue${from}: ${n} ${n === 1 ? 'item' : 'items'}`
}
