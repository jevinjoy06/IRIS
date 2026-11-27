// Pure rules for proactive cards (no DOM, no store): when a card may auto-dismiss, when it deserves an
// OS toast, which links may be opened, and the nudge_feedback wire message. Tested in test/proactive_delivery.test.mjs.

export const VISIBLE_TTL_MS = 8000

// Info cards that IRIS itself marked sticky (every play card) or that carry a toast never vanish on their own.
export function autoDismisses(card) {
  if (!card || card.kind === 'confirmation') return false
  if (card.sticky || card.toast) return false
  const level = card.level || 'info'
  return level === 'info'
}

// Only time the card is actually on screen AND the window is focused counts toward its TTL.
export function addVisibleTime(visibleMs, { focused, visible = true }, dtMs) {
  return focused && visible ? (visibleMs || 0) + Math.max(0, dtMs) : visibleMs || 0
}

export function expired(card, visibleMs) {
  return autoDismisses(card) && (visibleMs || 0) >= VISIBLE_TTL_MS
}

// Background window + something that matters => OS notification.
export function shouldToast(card, focused) {
  if (!card || focused || card.handled) return false
  if (card.kind === 'confirmation') return true
  return card.level === 'warn' || card.level === 'suggest' || card.toast === true
}

const OPEN_HOSTS = ['meet.google.com', 'zoom.us', 'teams.microsoft.com', 'github.com']

// "open" actions: https only, host in a fixed allowlist (plus the user's Canvas host). Anything else is
// shown as text, never linked.
export function openAllowed(url, extraHosts = []) {
  let u
  try {
    u = new URL(String(url))
  } catch {
    return false
  }
  if (u.protocol !== 'https:' || u.username || u.password) return false
  const host = u.hostname.toLowerCase()
  return [...OPEN_HOSTS, ...extraHosts.map((h) => String(h).toLowerCase()).filter(Boolean)].some(
    (h) => host === h || host.endsWith('.' + h),
  )
}

export const VERDICTS = ['dismiss', 'snooze', 'useful', 'acted', 'less', 'never', 'expired']

export function feedbackMessage(card, verdict, until) {
  if (!card?.id || !VERDICTS.includes(verdict)) return null
  const msg = { type: 'nudge_feedback', nudge_id: card.id, verdict }
  if (verdict === 'snooze') msg.until = Number.isFinite(until) ? until : Date.now() + 3600_000
  return msg
}
