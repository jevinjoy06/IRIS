// Formatting for the Assignments view (R2-05 A3). Pure; the hub merges and stores, this words dates and builds bodies.

const DAY_MS = 86400000
const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
const SOURCE = { feeds: 'Calendar feed', courses: 'Course', tasks: 'Tasks', manual: 'Added by you' }
const two = (n) => String(n).padStart(2, '0')

export const sourceLabel = (s) => SOURCE[s] || 'Other'

// How far off a due time (epoch seconds) is, in plain words: "overdue by 2 days", "due today 17:00", "due Thu 17:00".
export function dueText(due, nowMs = Date.now()) {
  const t = Number(due)
  if (!Number.isFinite(t) || t <= 0) return 'no due date'
  const d = new Date(t * 1000)
  const clock = `${two(d.getHours())}:${two(d.getMinutes())}`
  const startOfDay = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const days = Math.round((startOfDay(d) - startOfDay(new Date(nowMs))) / DAY_MS)
  if (t * 1000 < nowMs) return days === 0 ? `overdue, was due ${clock}` : `overdue by ${Math.abs(days)} day${Math.abs(days) === 1 ? '' : 's'}`
  if (days === 0) return `due today ${clock}`
  if (days === 1) return `due tomorrow ${clock}`
  if (days < 7) return `due ${DAYS[d.getDay()]} ${clock}`
  return `due ${d.getMonth() + 1}/${d.getDate()} ${clock}`
}

// 'overdue' | 'soon' (within 48 h) | 'later' — drives the chip tone.
export function urgency(due, nowMs = Date.now()) {
  const t = Number(due) * 1000
  if (!Number.isFinite(t)) return 'later'
  if (t < nowMs) return 'overdue'
  return t - nowMs <= 2 * DAY_MS ? 'soon' : 'later'
}
export const toneOf = (u) => (u === 'overdue' ? 'fail' : u === 'soon' ? 'warn' : 'plain')

// Group open assignments: overdue, this week, later. Rows without an id are dropped; sorted by due inside each group.
export function groups(rows, nowMs = Date.now()) {
  const list = (Array.isArray(rows) ? rows : []).filter((r) => r && typeof r === 'object' && Number.isInteger(r.id)).sort((a, b) => (a.due || 0) - (b.due || 0))
  const out = { overdue: [], week: [], later: [] }
  for (const r of list) {
    const t = Number(r.due) * 1000
    if (t < nowMs) out.overdue.push(r)
    else if (t - nowMs <= 7 * DAY_MS) out.week.push(r)
    else out.later.push(r)
  }
  return [['overdue', 'Overdue', out.overdue], ['week', 'Next 7 days', out.week], ['later', 'Later', out.later]].filter(([, , l]) => l.length)
}

// The body for POST /api/study/assignments from the add form. Local date + time become an offset-bearing ISO string,
// because the hub reads a zone-less time as UTC. Returns { error } for anything unusable.
export function addBody({ title, course, date, time }) {
  const t = String(title || '').replace(/\s+/g, ' ').trim()
  if (!t) return { error: 'Give it a title.' }
  if (t.length > 160) return { error: 'The title is too long (160 characters).' }
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(date || ''))) return { error: 'Pick a due date.' }
  const hhmm = /^\d{2}:\d{2}$/.test(String(time || '')) ? time : '23:59'
  const [y, mo, d] = date.split('-').map(Number)
  const [h, mi] = hhmm.split(':').map(Number)
  const local = new Date(y, mo - 1, d, h, mi)
  if (Number.isNaN(local.getTime()) || local.getMonth() !== mo - 1) return { error: 'That date is not valid.' }
  return { body: { title: t, course: String(course || '').replace(/\s+/g, ' ').trim().slice(0, 60), due: local.toISOString() } }
}

export const statusBody = (status) => (['open', 'done', 'dismissed'].includes(status) ? { status } : null)
