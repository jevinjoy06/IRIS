import { kindOf } from './approval.js'

// The orb's presentation table (r7 section 4). Pure: the canvas, the wash and the label all read from here so
// "hue says who must act; motion says what IRIS is doing" lives in one place and is unit-tested.
//
//   state     the orb state ('idle' | 'listening' | 'thinking' | 'acting' | 'speaking' | 'attention' | 'disconnected' | 'failed')
//   hue       blue (IRIS) | mint (listening) | ice (thinking, working) | amber (needs you) | grey (offline) | red (failed)
//   spinS     mesh rotation period in seconds (0 = still)
//   breathe   slow 2 % breathe (stops at rest and at night)
//   level     the core follows voice level (listening, speaking)
//   labels    plain words under the orb

export const ORB_STATES = {
  idle: { hue: 'blue', spinS: 60, breathe: true, level: false, label: 'Ready' },
  listening: { hue: 'mint', spinS: 40, breathe: false, level: true, label: 'Listening' },
  thinking: { hue: 'ice', spinS: 14, breathe: false, level: false, label: 'Thinking' },
  acting: { hue: 'ice', spinS: 6, breathe: false, level: false, label: 'Working on it' },
  speaking: { hue: 'blue', spinS: 30, breathe: false, level: true, label: 'Speaking' },
  attention: { hue: 'amber', spinS: 90, breathe: false, level: false, label: 'Needs you' },
  disconnected: { hue: 'grey', spinS: 0, breathe: false, level: false, label: "Can't reach your hub" },
  failed: { hue: 'red', spinS: 0, breathe: false, level: false, label: 'Something went wrong' },
}

// [dark, light] RGB. Light draws the dark variant of each hue (token table, section 3.3) on a tinted halo.
export const HUES = {
  blue: { dark: [134, 173, 255], light: [37, 82, 196] },
  mint: { dark: [110, 231, 200], light: [0, 112, 91] },
  ice: { dark: [220, 230, 255], light: [61, 75, 122] },
  amber: { dark: [242, 184, 75], light: [138, 90, 0] },
  grey: { dark: [132, 140, 160], light: [89, 98, 120] },
  red: { dark: [255, 122, 110], light: [180, 35, 24] },
}

export const REST_AFTER_MS = 60000
export const NIGHT_CAPTION_MS = 30000
export const FAIL_FLASH_MS = 2000
export const HEARD_GROW = 0.06

/** -> { label, hue, rgb, spinS, breathe, level, still, opacity, rim, grow, fps } for a state. Unknown states read as idle. */
export function orbPresentation(state, { night = false, rest = false, reduced = false, light = false } = {}) {
  const base = ORB_STATES[state] || ORB_STATES.idle
  const listening = state === 'listening'
  // Night: dim to 50 %, nothing animates except Listening. Reduced motion: nothing animates at all.
  const asking = state === 'attention' || state === 'failed'
  const still = reduced || (night && !listening && !asking)
  return {
    state: ORB_STATES[state] ? state : 'idle',
    label: base.label,
    hue: base.hue,
    rgb: HUES[base.hue][light ? 'light' : 'dark'],
    spinS: still ? 0 : base.spinS,
    breathe: base.breathe && !rest && !still,
    level: base.level && !reduced,
    still,
    opacity: state === 'disconnected' ? 0.45 : night && !asking ? 0.5 : 1,
    // Reduced motion keeps listening/speaking readable with a heavier rim instead of movement.
    rim: reduced && base.level ? 2.5 : 0,
    grow: listening && !reduced ? HEARD_GROW : 0,
    fps: base.level ? 60 : 30,
  }
}

const toMin = (hhmm) => {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || '').trim())
  if (!m || +m[1] > 23 || +m[2] > 59) return null
  return +m[1] * 60 + +m[2]
}

/** "23:00-07:00" (may wrap midnight) contains `date`'s local time? Junk -> false. */
export function inQuietHours(range, date = new Date()) {
  const parts = String(range || '').split('-')
  if (parts.length !== 2) return false
  const a = toMin(parts[0]), b = toMin(parts[1])
  if (a == null || b == null || a === b) return false
  const now = date.getHours() * 60 + date.getMinutes()
  return a < b ? now >= a && now < b : now >= a || now < b
}

/** Night dimming applies in quiet hours, or whenever quiet mode is on. */
export const isNight = (settings, date = new Date()) =>
  Boolean(settings && typeof settings === 'object' && (settings.quiet === true || inQuietHours(settings.quiet_hours, date)))

const ORDINARY_RISK = ['none', 'low', 'medium']

/**
 * 0 = needs extra care (always-confirm, destructive/outbound/spend, email/home/spend tools, an unknown risk, a device
 * asking for access), 1 = an ordinary approval, 3 = an FYI card. Fail closed: anything unclassifiable is 0.
 */
export function urgency(item, kind = 'confirm') {
  if (kind === 'device') return 0
  if (kind === 'info') return 3
  if (!item || item.foreverGated === true || !ORDINARY_RISK.includes(item.risk)) return 0
  return ['email', 'spend', 'home', 'install'].includes(kindOf(item)) ? 0 : 1
}

/** Decisions that live in the Needs you queue but are not cards: pending approvals and quarantined items. */
const listLen = (v) => (Array.isArray(v) ? v.length : 0)
export const isDecisionCard = (c) => c?.kind === 'confirmation'

/** The one number the Needs you badge, the Today strip and Ambient all use. */
export const needsCount = (s) =>
  listLen(s?.confirmations) + listLen(s?.deviceRequests) + listLen(s?.approvals) + listLen(s?.quarantine) + (Array.isArray(s?.cards) ? s.cards.filter(isDecisionCard).length : 0)

/**
 * Which card Ambient shows (never more than one) and what waits behind it. The shown card is the MOST URGENT decision
 * (rank 0 before ordinary approvals before FYI cards), oldest first inside a rank, so a benign or attacker-queued card
 * can never sit in front of an always-confirm / outbound / destructive item, and a flood of benign ones cannot starve it.
 * A new item only displaces the shown one when it is strictly more urgent, never a lower one (no reorder under a
 * reader's hands). `more` counts every other decision (incl. proactive confirmations, pending approvals, quarantine);
 * `updates` counts hidden FYI cards separately; `urgent` is how many hidden decisions need extra care.
 * -> { kind: 'confirm'|'device'|'proactive'|null, index, more, updates, urgent, decision }
 */
export function ambientSlot({ confirmations = [], deviceRequests = [], cards = [], approvals = [], quarantine = [] } = {}) {
  const cand = []
  confirmations.forEach((c, i) => cand.push({ kind: 'confirm', index: i, rank: urgency(c), order: i }))
  // Devices and cards arrive newest first: the oldest is last.
  deviceRequests.forEach((r, i) => cand.push({ kind: 'device', index: i, rank: 0, order: 1e6 + (deviceRequests.length - 1 - i) }))
  cards.forEach((c, i) => cand.push({ kind: 'proactive', index: i, rank: isDecisionCard(c) ? urgency(c) : 3, order: 2e6 + (cards.length - 1 - i), decision: isDecisionCard(c) }))
  cand.sort((a, b) => a.rank - b.rank || a.order - b.order)
  const queued = listLen(approvals) + listLen(quarantine)
  const hidden = cand.slice(1)
  const decisions = (c) => c.kind !== 'proactive' || c.decision
  const top = cand[0]
  const more = hidden.filter(decisions).length + queued
  const urgent = hidden.filter((c) => decisions(c) && c.rank === 0).length + queued
  const updates = hidden.filter((c) => !decisions(c)).length
  if (!top) return { kind: null, index: 0, more, updates: 0, urgent, decision: false }
  return { kind: top.kind, index: top.index, more, updates, urgent, decision: decisions(top) }
}

const cap = (n) => (n > 99 ? '99+' : String(n))
export const moreLine = (n, { updates = 0, urgent = 0 } = {}) => {
  const parts = []
  if (n > 0) parts.push(`${cap(n)} more ${n === 1 ? 'thing needs' : 'things need'} you${urgent > 0 ? `, ${cap(Math.min(urgent, n))} needing extra care` : ''}`)
  if (updates > 0) parts.push(`${cap(updates)} ${updates === 1 ? 'update' : 'updates'}`)
  return parts.join(' · ')
}
