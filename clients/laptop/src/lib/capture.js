// Formatting for the Inbox view (R2-02 Q3). Pure; the hub parses and routes, this only words what it did.

const KIND = { task: 'Task', event: 'Event', note: 'Note' }
const TARGET = {
  vault: 'Notes inbox', google_tasks: 'Google Tasks', ms_todo: 'Microsoft To Do',
  google_event: 'Google Calendar', ms_event: 'Outlook Calendar',
}
const STATUS = { new: 'Saving', routed: 'Saved', failed: 'Failed', undone: 'Undone' }
const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']

const two = (n) => String(n).padStart(2, '0')

// "Thu 17:00" for a timed due, "Thu 11/20" for all-day; '' when there is none or it does not parse.
export function dueLabel(due, allDay = false) {
  if (!due) return ''
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/.exec(String(due))
  if (!m) return ''
  // Wall-clock fields as the hub wrote them: build in UTC so the viewer's own zone never shifts the day.
  const day = DAYS[new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])).getUTCDay()]
  return allDay || m[4] == null ? `${day} ${m[2]}/${m[3]}` : `${day} ${two(+m[4])}:${m[5]}`
}

export const kindLabel = (k) => KIND[k] || 'Note'
export const targetLabel = (t) => TARGET[t] || (t ? String(t) : '')
export const statusLabel = (s) => STATUS[s] || 'Saved'

// The chip text: "Task, Thu 17:00".
export function chipText(row) {
  const due = dueLabel(row?.due, row?.all_day)
  return due ? `${kindLabel(row?.kind)}, ${due}` : kindLabel(row?.kind)
}

export const tone = (s) => (s === 'failed' ? 'fail' : s === 'undone' ? 'plain' : s === 'routed' ? 'ok' : 'warn')

// Only a saved capture can be undone.
export const canUndo = (row) => Boolean(row) && row.status === 'routed' && Number.isInteger(row.id)

// Newest first; drops rows that are not objects with an integer id.
export function sortInbox(rows) {
  return (Array.isArray(rows) ? rows : [])
    .filter((r) => r && typeof r === 'object' && Number.isInteger(r.id))
    .sort((a, b) => (b.created || 0) - (a.created || 0) || b.id - a.id)
}

// "5 min ago" from an epoch-seconds created time.
export function ago(created, nowMs = Date.now()) {
  if (!created) return ''
  const s = Math.max(0, Math.round(nowMs / 1000 - Number(created)))
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}
