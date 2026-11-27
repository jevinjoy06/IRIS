// Pure helpers for the Courses and Cards views (no DOM, no store). Tested in test/study.test.mjs.

export function groupDrafts(drafts) {
  const by = new Map()
  for (const d of Array.isArray(drafts) ? drafts : []) {
    const k = d?.deck || 'default'
    if (!by.has(k)) by.set(k, [])
    by.get(k).push(d)
  }
  return [...by.entries()].map(([deck, cards]) => ({ deck, cards }))
}

// Only ids of drafts that are still shown and ticked (a stale selection never reaches the hub).
export function selectedIds(drafts, picked) {
  const set = picked instanceof Set ? picked : new Set(picked || [])
  return (Array.isArray(drafts) ? drafts : []).map((d) => d.id).filter((id) => Number.isInteger(id) && set.has(id))
}

export const reviewBody = (action, ids) => (['approve', 'reject'].includes(action) && ids.length ? { action, ids } : null)

export function fmtMinutes(n) {
  const m = Math.max(0, Math.round(Number(n) || 0))
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h${m % 60 ? ` ${m % 60} min` : ''}`
}

// Facts -> [{ field, values: [] }] in first-seen order.
export function factsByField(facts) {
  const by = new Map()
  for (const f of Array.isArray(facts) ? facts : []) {
    if (!f?.field) continue
    if (!by.has(f.field)) by.set(f.field, [])
    by.get(f.field).push(String(f.value ?? ''))
  }
  return [...by.entries()].map(([field, values]) => ({ field, values }))
}

// Lecture summaries saved for a course (R2-04 P2), newest first: [{ title, date, lines }]. The hub may send none.
export function lectureRows(course) {
  const list = Array.isArray(course?.lectures) ? course.lectures : []
  return list
    .filter((l) => l && typeof l === 'object')
    .map((l) => ({ title: String(l.title || 'Lecture').slice(0, 120), date: String(l.date || '').slice(0, 10), lines: Math.max(0, Number(l.lines) || 0) }))
    .sort((a, b) => b.date.localeCompare(a.date))
    .slice(0, 10)
}
