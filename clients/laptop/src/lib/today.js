import { urgency, isDecisionCard } from './orb.js'
// Formatting for the Today view (R2-18 T2). Pure: the hub aggregates (GET /api/today), this only words it.
// Every source arrives as { status, items }; one that timed out or failed only blanks its own section.

export const ONBOARDING_HIDDEN_KEY = 'iris.onboarding.hidden'

const ORDER = ['calendar', 'assignments', 'mail', 'captures', 'alarms', 'city', 'machine']
const TITLE = {
  calendar: 'Schedule', assignments: 'Due soon', mail: 'Mail', captures: 'Captured today',
  alarms: 'Alarms', city: 'Getting around', machine: 'Machines',
}
const STATUS_NOTE = {
  unavailable: 'Not connected', timeout: 'Took too long to load', error: 'Could not load this section',
}
const NOUN = { calendar: ['event', 'events'], assignments: ['due', 'due'], mail: ['mail needing you', 'mail needing you'], captures: ['capture', 'captures'], alarms: ['alarm', 'alarms'] }

const str = (v, n = 160) => (typeof v === 'string' ? v.replace(/[\u0000-\u001f\u007f<>]/g, ' ').trim().slice(0, n) : typeof v === 'number' ? String(v) : '')
const two = (n) => String(n).padStart(2, '0')

// "09:30" from the ISO wall-clock the hub wrote (never shifted into the viewer's zone); '' when it does not parse.
export function timeLabel(iso, allDay = false) {
  if (allDay) return 'All day'
  const m = /[T ](\d{2}):(\d{2})/.exec(String(iso || ''))
  return m ? `${two(+m[1])}:${m[2]}` : ''
}

const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
function dayLabel(iso, todayIso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ''))
  if (!m) return ''
  const d = `${m[1]}-${m[2]}-${m[3]}`
  if (todayIso && d === todayIso) return 'today'
  if (todayIso && d < todayIso) return 'overdue'
  return DAYS[new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])).getUTCDay()]
}

function epochToIso(v) {
  return typeof v === 'number' && Number.isFinite(v) ? new Date(v * 1000).toISOString() : v
}

// One display row from a source item. Sources differ; every field is optional.
export function rowOf(name, item, todayIso) {
  if (!item || typeof item !== 'object') return null
  const primary = str(item.title) || str(item.label) || str(item.subject) || str(item.name) || str(item.text)
  if (!primary) return null
  let secondary = ''
  if (name === 'calendar') secondary = [timeLabel(item.start, item.all_day === true), item.end && !item.all_day ? `to ${timeLabel(item.end)}` : ''].filter(Boolean).join(' ')
  else if (name === 'alarms') secondary = timeLabel(item.at)
  else if (name === 'assignments') secondary = [str(item.course, 40), dayLabel(epochToIso(item.due), todayIso) || ''].filter(Boolean).join(', ')
  else if (name === 'captures') secondary = [str(item.kind, 12), timeLabel(item.due) ? `due ${dayLabel(item.due, todayIso)} ${timeLabel(item.due)}` : ''].filter(Boolean).join(', ')
  else secondary = str(item.detail) || str(item.note) || ''
  return { key: `${name}-${item.id ?? primary}-${secondary}`, primary, secondary, tone: item.status === 'failed' || item.overdue === true ? 'fail' : 'plain' }
}

// -> [{ id, title, status, note, rows }] in display order. Unknown sections are appended; junk is tolerated.
export function sections(data) {
  const src = data && typeof data === 'object' && data.sources && typeof data.sources === 'object' ? data.sources : {}
  const todayIso = typeof data?.date === 'string' ? data.date : ''
  const names = [...ORDER.filter((n) => n in src), ...Object.keys(src).filter((n) => !ORDER.includes(n))]
  return names.map((id) => {
    const s = src[id] && typeof src[id] === 'object' ? src[id] : {}
    const status = typeof s.status === 'string' ? s.status : 'error'
    const rows = status === 'ok' && Array.isArray(s.items) ? s.items.map((it) => rowOf(id, it, todayIso)).filter(Boolean) : []
    return { id, title: TITLE[id] || id.replace(/_/g, ' '), status, note: STATUS_NOTE[status] || '', rows }
  })
}

// A section with nothing to say and nothing wrong stays out of the way; a failed one stays visible with its note.
export const visible = (sec) => sec.rows.length > 0 || Boolean(sec.note && sec.status !== 'unavailable')

// "3 events, 2 due, 1 alarm" for the compact Ambient card; '' when the day is empty.
export function summary(data) {
  const parts = []
  for (const s of sections(data)) {
    const n = s.rows.length
    if (!n || !NOUN[s.id]) continue
    parts.push(`${n} ${NOUN[s.id][n === 1 ? 0 : 1]}`)
  }
  return parts.join(', ')
}

export const anyFailed = (data) => sections(data).some((s) => s.status === 'timeout' || s.status === 'error')

// Landing on Today instead of Tasks only once the first-run card has been dismissed or completed.
export function shouldDefaultToToday(view, hiddenFlag) {
  return view === 'tasks' && hiddenFlag === '1'
}

export function onboardingDone(storage) {
  try {
    return (storage || globalThis.localStorage)?.getItem(ONBOARDING_HIDDEN_KEY) === '1'
  } catch {
    return false
  }
}

// ---- Today v2 (r7 U11) -------------------------------------------------------------------------------------------
// The needs-you strip, the "away" line, what IRIS is working on, done today with undo, and the finish-setting-up rows.
// Pure: components pass in store slices. Every string that came from the hub or a model is cleaned by the caller's
// sanitizer (`clean`), never trusted here.

export const AWAY_SEEN_KEY = 'iris.away.seen'
export const NEEDS_STRIP_ROWS = 3
const cap99 = (n) => (n > 99 ? '99+' : String(n))
const plural = (n, one, many) => `${cap99(n)} ${n === 1 ? one : many}`

/** "Good evening" for the hour; plain, no exclamation marks. */
export function greeting(date = new Date(), name = '') {
  const h = date.getHours()
  const part = h < 5 ? 'Good evening' : h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening'
  const who = typeof name === 'string' ? name.trim() : ''
  return who ? `${part}, ${who}` : part
}

/**
 * The decisions waiting, oldest first: approvals then device requests. `clean` sanitizes model/hub text.
 * -> { count, label, rows: [{ key, kind, title, level, meta }], more } (rows are capped; `more` is what the cap hides).
 * Review never decides anything: it only opens the Needs you page where the full card lives.
 */
export function needsStrip({ confirmations = [], deviceRequests = [], cards = [], approvals = [], quarantine = [] } = {}, { clean = (s) => String(s ?? ''), sentence, reversibility } = {}) {
  const rows = []
  for (const c of confirmations) {
    const rev = reversibility ? reversibility(c) : null
    rows.push({
      key: `c-${c.requestId}`,
      kind: 'approval',
      rank: urgency(c),
      title: clean(sentence ? sentence(c) : c?.reason || 'IRIS wants your OK').slice(0, 140),
      level: rev ? rev.level : 'unknown',
      meta: rev ? rev.label : '',
    })
  }
  for (const r of deviceRequests) {
    rows.push({ key: `d-${r.user_code}`, kind: 'device', rank: 0, title: `A new device wants access: ${clean(r.device_name || 'unknown device').slice(0, 60)}`, level: 'unknown', meta: 'Needs your check' })
  }
  for (const c of cards.filter(isDecisionCard)) {
    rows.push({ key: `p-${c.id}`, kind: 'approval', rank: urgency(c), title: clean(String(c.title || 'A task is waiting for your OK')).slice(0, 140), level: 'unknown', meta: 'Needs your check' })
  }
  // Queued approvals and quarantined items are counted and listed generically: their text is tainted, so it is not shown here.
  for (const [i] of (Array.isArray(approvals) ? approvals : []).entries()) rows.push({ key: `a-${i}`, kind: 'approval', rank: 0, title: 'A saved approval is waiting', level: 'unknown', meta: 'Needs your check' })
  for (const [i] of (Array.isArray(quarantine) ? quarantine : []).entries()) rows.push({ key: `q-${i}`, kind: 'approval', rank: 0, title: 'A held item needs your review', level: 'unknown', meta: 'Needs your check' })
  // Most urgent first (stable: oldest first inside a rank) so the capped rows never bury an always-confirm item.
  rows.sort((a, b) => a.rank - b.rank)
  const count = rows.length
  return {
    count,
    label: count === 1 ? '1 thing needs you' : `${cap99(count)} things need you`,
    rows: rows.slice(0, NEEDS_STRIP_ROWS),
    more: Math.max(0, count - NEEDS_STRIP_ROWS),
  }
}

/** "While you were away" from the latest digest: a plain count line, or null when there is nothing to say. */
export function awayLine(digest) {
  if (!digest || typeof digest !== 'object') return null
  const n = (k) => {
    const c = Number(digest.counts?.[k])
    if (Number.isFinite(c) && c >= 0) return c
    return Array.isArray(digest.sections?.[k]) ? digest.sections[k].length : 0
  }
  const did = n('did'), unsure = n('unsure'), approval = n('approval')
  const parts = []
  if (did) parts.push(`${plural(did, 'thing', 'things')} done`)
  if (unsure) parts.push(`${plural(unsure, 'thing', 'things')} IRIS was unsure about`)
  if (approval) parts.push(`${plural(approval, 'decision', 'decisions')} waiting`)
  if (!parts.length) return null
  return { id: String(digest.id ?? ''), text: `While you were away: ${parts.join(', ')}.` }
}

// "Away" is shown once: dismissing it in Today or in Ambient marks the digest as seen for both.
export function awaySeen(id, storage) {
  try {
    return (storage || globalThis.localStorage)?.getItem(AWAY_SEEN_KEY) === String(id)
  } catch {
    return false
  }
}
export function markAwaySeen(id, storage) {
  try {
    ;(storage || globalThis.localStorage)?.setItem(AWAY_SEEN_KEY, String(id))
  } catch {
    /* storage unavailable: hidden for this session by the caller */
  }
}

const sameDay = (iso, now) => {
  const t = Date.parse(iso || '')
  if (!Number.isFinite(t)) return false
  const a = new Date(t), b = new Date(now)
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
}

/** Tasks running now, newest first, each with its last few steps. The `__turn` placeholder is not a task. */
export function workingOn(tasks = [], { maxTasks = 3, maxSteps = 4 } = {}) {
  return tasks
    .filter((t) => t && t.status === 'running' && t.id !== '__turn')
    .slice(0, maxTasks)
    .map((t) => ({
      id: t.id,
      title: t.title || 'Working',
      steps: (t.steps || []).slice(-maxSteps).map((s) => ({ id: s.id, title: s.title || 'Step', state: s.status === 'running' ? 'now' : s.status === 'ok' ? 'done' : s.status === 'fail' ? 'failed' : s.status === 'declined' ? 'declined' : 'done' })),
    }))
}

/**
 * Done today: finished tasks and the digest's "did" lines, newest first, capped. A row offers Undo only when the hub
 * said so (`undo` with an open journal id); nothing is ever offered undo on a guess.
 */
export function doneToday({ tasks = [], digest = null, now = Date.now(), max = 6 } = {}, undoOpen = (u) => !!u?.journal_id) {
  const rows = []
  const seen = new Set()
  const push = (key, text, undo, tainted) => {
    const k = String(text).trim().toLowerCase()
    if (!k || seen.has(k)) return
    seen.add(k)
    rows.push({ key, text: String(text).trim(), undo: undo && undoOpen(undo) ? undo : null, tainted: Boolean(tainted) })
  }
  for (const t of tasks) {
    if (t && t.status === 'done' && sameDay(t.finishedAt, now)) push(`t-${t.id}`, t.summary || t.title || '', null, false)
  }
  const did = Array.isArray(digest?.sections?.did) ? digest.sections.did : []
  did.forEach((l, i) => push(`g-${i}`, typeof l === 'string' ? l : l?.text || '', l?.undo, l?.tainted))
  return { rows: rows.slice(0, max), more: Math.max(0, rows.length - max) }
}

/** Unfinished setup items as one-line rows (the list disappears when empty). Items arrive from buildChecklist. */
export function setupRows(items = []) {
  return items.filter((i) => i && !i.done).map((i) => ({ id: i.id, title: i.title, body: i.body, action: i.action || null }))
}
