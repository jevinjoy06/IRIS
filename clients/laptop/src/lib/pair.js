// Pure helpers for the "Pair a device" dialog (Settings -> Devices & access). No React, no network, so they are
// unit-tested directly (test/pair.test.mjs).

// 'bcdfghjk' / 'BCDF-GHJK' -> 'BCDF-GHJK'. Anything that is not 8 code letters is returned trimmed and upper-cased.
export function formatCode(code) {
  const raw = String(code || '')
    .replace(/[\s-]/g, '')
    .toUpperCase()
  return raw.length === 8 ? `${raw.slice(0, 4)}-${raw.slice(4)}` : raw
}

// Whole seconds left until `expiresAt` (epoch seconds), never negative.
export function secondsLeft(expiresAt, now = Date.now()) {
  const left = Math.ceil(Number(expiresAt) - now / 1000)
  return Number.isFinite(left) ? Math.max(0, left) : 0
}

// 299 -> '4:59'
export function fmtClock(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

// The one state the dialog shows: 'creating' | 'waiting' | 'connected' | 'expired' | 'cancelled' | 'error'.
// The hub is the authority (status poll); the local clock only upgrades 'waiting' to 'expired' between polls.
export function pairState({ ticket, status, remaining, error }) {
  if (error && !ticket) return 'error'
  if (!ticket) return 'creating'
  const st = status?.status
  if (st === 'connected') return 'connected'
  if (st === 'cancelled') return 'cancelled'
  if (st === 'expired' || remaining <= 0) return 'expired'
  return 'waiting'
}

// Hub addresses to type on the other device, best first. Falls back to a hint when the hub reported none.
export function hubAddresses(ticket) {
  const list = Array.isArray(ticket?.addresses) ? ticket.addresses.filter((a) => typeof a === 'string' && a) : []
  return list.slice(0, 4)
}

// The command to run on a laptop, with this hub's best address filled in.
export function laptopCommand(ticket) {
  return 'python clients/laptop/main.py --pair'
}
