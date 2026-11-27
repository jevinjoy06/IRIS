// U13: the Scheduled place (r7 section 2). One list of everything IRIS does on its own or on a cue.
// The hub's aggregate `GET /api/scheduled` ({kind, id, title, next_run, last_result, paused}) is used when it exists;
// until then the list is built from the per-module endpoints. Pure, so node can test it.
import { plainText } from './autonomy.js'
import { ago } from './watches.js'

export const KIND_LABEL = { schedule: 'Repeats', watch: 'Watch', automation: 'Automation', alarm: 'Alarm' }

/** The chip text for a row. A schedule built from the per-module list that has no interval runs once; "Repeats" would be wrong. */
export const kindLabel = (r) => (r.kind === 'schedule' && (r.oneOff || (r.via === 'module' && !r.every)) ? 'One time' : KIND_LABEL[r.kind] || r.kind)

/** Copy only: a change notice from a watch of web or email content is a card on screen and is never read aloud. */
export const WATCH_NOTE = 'A watch tells you with a card on screen. IRIS never reads the notice out loud, because the text came from outside.'

export const EMPTY = {
  title: 'Nothing is scheduled yet',
  body: 'Ask IRIS: "every morning at 8, tell me what is on my calendar" or "tell me when this page changes". It shows up here, and you can pause it any time.',
}

const list = (v, ...keys) => (Array.isArray(v) ? v : keys.map((k) => v?.[k]).find(Array.isArray) || [])

function every(sec) {
  const s = Number(sec)
  if (!Number.isFinite(s) || s <= 0) return ''
  if (s % 86400 === 0) return s === 86400 ? 'every day' : `every ${s / 86400} days`
  if (s % 3600 === 0) return s === 3600 ? 'every hour' : `every ${s / 3600} hours`
  if (s % 60 === 0) return s === 60 ? 'every minute' : `every ${s / 60} minutes`
  return `every ${s} seconds`
}

/** "in 5 min", "tomorrow 08:00" style text for a next-run time; junk gives ''. */
export function nextText(iso, now = Date.now()) {
  const t = Date.parse(iso || '')
  if (!Number.isFinite(t)) return ''
  const s = Math.round((t - now) / 1000)
  if (s <= 0) return 'due now'
  if (s < 60) return 'in under a minute'
  if (s < 3600) return `in ${Math.round(s / 60)} min`
  if (s < 86400) return `in ${Math.round(s / 3600)} h`
  return `in ${Math.round(s / 86400)} d`
}

/** Rows from the hub's aggregate. Unknown kinds are kept (shown under their own name) so a newer hub never loses a row. */
export function fromAggregate(data) {
  return list(data, 'items', 'scheduled').map((r) => ({
    kind: String(r.kind || 'schedule'), id: String(r.id ?? ''), title: plainText(r.title || 'Untitled', 120),
    next: r.next_run || null, every: every(r.interval_s), last: r.last_result ? plainText(r.last_result, 120) : '', paused: !!r.paused,
    proposed: false, via: 'aggregate', oneOff: r.type === 'one_off',
    // hub: a protected schedule guards something (for example a nightly backup); pausing it takes an explicit confirm
    protected: r.protected === true, protectionPaused: r.protection_paused === true,
    // absent on an older hub: assume the hub offers the action; present: obey it (a one-off or alarm has neither)
    canPause: r.can_pause === undefined ? true : r.can_pause === true, canResume: r.can_resume === undefined ? true : r.can_resume === true,
  }))
}

/** True when the hub says any protection is switched off right now (top level flag of the aggregate). */
export const protectionPausedAny = (data) => data?.protection_paused === true || list(data, 'items', 'scheduled').some((r) => r?.protection_paused === true)

/** What the owner is asked before a protected row is paused. */
export const PROTECTED_CONFIRM = {
  title: 'Pause a protected schedule?',
  body: 'This schedule protects something, such as a backup. While it is paused that protection is off until you resume it.',
  yes: 'Pause protection',
  no: 'Keep it running',
}

/** Rows from the per-module endpoints: schedules (goal text), watches and automations. */
export function fromModules({ schedules, watches, automations } = {}) {
  const out = []
  for (const s of list(schedules, 'schedules')) {
    out.push({ kind: 'schedule', id: String(s.id), title: plainText(s.goal || 'Untitled', 120), next: s.next_run || null, every: every(s.interval_s), last: '', paused: s.enabled === false || s.enabled === 0 || s.paused === 1 || s.paused === true, proposed: false, via: 'module' })
  }
  for (const w of list(watches, 'watches')) {
    out.push({ kind: 'watch', id: String(w.id), title: plainText(w.label || w.target_display || 'Watch', 120), next: null, last: w.last_change_at ? `changed ${ago(w.last_change_at)}` : '', paused: w.status === 'paused', proposed: w.status === 'proposed', via: 'module' })
  }
  for (const r of list(automations, 'rules')) {
    if (r.status === 'deleted') continue
    out.push({ kind: 'automation', id: String(r.id), title: plainText(r.name || 'Automation', 120), next: null, last: '', paused: r.status !== 'enabled' && r.status !== 'proposed', proposed: r.status === 'proposed', via: 'module' })
  }
  return out
}

/** Soonest first; things with no time (watches, automations) follow; paused ones sink; drafts wait at the top for a decision. */
export function sortRows(rows) {
  const rank = (r) => (r.proposed ? 0 : r.paused ? 2 : 1)
  const t = (r) => (Date.parse(r.next || '') || Infinity)
  return [...rows].sort((a, b) => rank(a) - rank(b) || t(a) - t(b) || a.title.localeCompare(b.title))
}

/** The one line under a row's title. */
export function whenLine(r, now = Date.now()) {
  if (r.proposed) return 'Waiting for you to turn it on'
  if (r.protected && (r.protectionPaused || r.paused)) return 'Protection paused'
  if (r.paused) return 'Paused'
  const parts = [r.next ? `next ${nextText(r.next, now)}` : '', r.every || '', r.last || ''].filter(Boolean)
  return parts.join(', ') || 'Running'
}

/**
 * What the pause / resume button does for a row, or null when this hub offers none. Through the aggregate the hub
 * delegates; without it only watches can pause and resume (their own PATCH) and automations can be switched off (turning
 * one on is typed, so that stays in its own tab). Repeating schedules have no pause until the hub has the aggregate.
 */
export function pauseAction(r) {
  if (r.proposed) return null
  const enc = encodeURIComponent
  if (r.via === 'aggregate') {
    if ((r.paused ? r.canResume : r.canPause) === false) return null
    const a = { verb: r.paused ? 'Resume' : 'Pause', path: `/api/scheduled/${enc(r.kind)}/${enc(r.id)}/${r.paused ? 'resume' : 'pause'}`, method: 'POST', body: {} }
    // The hub answers 428 to a protected pause without {confirm:true}; that flag is only ever sent after the owner confirms.
    if (r.protected && !r.paused) return { ...a, confirm: PROTECTED_CONFIRM, confirmBody: { confirm: true } }
    return a
  }
  if (r.kind === 'watch') return { verb: r.paused ? 'Resume' : 'Pause', path: `/api/watches/${enc(r.id)}`, method: 'PATCH', body: { status: r.paused ? 'active' : 'paused' } }
  if (r.kind === 'automation' && !r.paused) return { verb: 'Pause', path: `/api/automations/${enc(r.id)}/disable`, method: 'POST', body: {} }
  return null
}

/** Where a row is managed in full. */
export const TAB_OF = { watch: 'watches', automation: 'automations', schedule: 'scheduled', alarm: 'scheduled' }
