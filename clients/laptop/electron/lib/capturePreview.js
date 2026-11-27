// Instant, offline "what will this become" chip for the quick-capture window (R2-02 Q3). A light guess only: the hub's
// parser (hub/capture/parse.py) is the authority and its real result replaces this chip after Enter.
const DAYS = { sun: 0, mon: 1, tue: 2, tues: 2, wed: 3, weds: 3, thu: 4, thur: 4, thurs: 4, fri: 5, sat: 6 }
const NAMES = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
const EVENT = /\b(meeting|meet|lunch|dinner|breakfast|appointment|appt|interview|dentist|doctor|class|lecture|exam|flight|coffee|standup|office hours)\b/i
const TASK = /\b(due|submit|finish|buy|pay|email|send|write|renew|book|order|pick up|remind(?: me)?|need to|have to|must|todo|to-do|turn in|study|read|clean|fix)\b/i
const TIME = /\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?(?![a-z])|\b(noon)\b/i
const DAY_RE = /\b(today|tonight|tomorrow|tmrw|sun|mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat)(?:day|sday|nesday|rsday|urday)?\b/i
const two = (n) => String(n).padStart(2, '0')

function timeOf(text) {
  const m = TIME.exec(text)
  if (!m) return null
  if (m[4]) return { h: 12, m: 0 }
  let h = Number(m[1])
  const min = m[2] ? Number(m[2]) : 0
  if (h < 1 || h > 12 || min > 59) return null
  if (m[3].toLowerCase() === 'p' && h < 12) h += 12
  if (m[3].toLowerCase() === 'a' && h === 12) h = 0
  return { h, m: min }
}

function dayOf(text, now) {
  const m = DAY_RE.exec(text)
  if (!m) return null
  const w = m[1].toLowerCase()
  if (w === 'today' || w === 'tonight') return now.getDay()
  if (w === 'tomorrow' || w === 'tmrw') return (now.getDay() + 1) % 7
  return DAYS[w] ?? null
}

// -> { kind: 'task'|'event'|'note', label: 'Task, Thu 17:00' }
function previewChip(text, now = new Date()) {
  const t = String(text || '').trim()
  if (!t) return { kind: 'note', label: '' }
  const day = dayOf(t, now)
  const time = timeOf(t)
  const kind = EVENT.test(t) && (time || day != null) ? 'event' : TASK.test(t) || day != null ? 'task' : 'note'
  const when = day != null ? `${NAMES[day]}${time ? ` ${two(time.h)}:${two(time.m)}` : ''}` : time ? `${two(time.h)}:${two(time.m)}` : ''
  const name = kind === 'event' ? 'Event' : kind === 'task' ? 'Task' : 'Note'
  return { kind, label: when ? `${name}, ${when}` : name }
}

module.exports = { previewChip }
