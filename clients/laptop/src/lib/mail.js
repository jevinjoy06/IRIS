// Formatting for the Mail view (R2-03 M3). Pure. Everything in a thread is third-party text: this only picks and words,
// the view renders it as plain text (never HTML) after sanitising.

export const BUCKETS = [
  ['urgent', 'Urgent'],
  ['needs_reply', 'Needs a reply'],
  ['fyi', 'FYI'],
  ['bulk', 'Bulk'],
]
const LABEL = { reply: 'Reply', action: 'Action', read_later: 'Read later', ignore: 'Ignore' }
const PROVIDER = { gmail: 'Gmail', graph: 'Outlook' }

export const providerLabel = (p) => PROVIDER[p] || 'Mail'
export const labelText = (l) => LABEL[l] || ''

// [{ id, title, count, rows }] in fixed order; counts come from the rows actually present so a stale `counts` never lies.
export function buckets(data) {
  const b = data && typeof data === 'object' && data.buckets && typeof data.buckets === 'object' ? data.buckets : {}
  return BUCKETS.map(([id, title]) => {
    const rows = (Array.isArray(b[id]) ? b[id] : []).filter((r) => r && typeof r === 'object' && typeof r.key === 'string')
    return { id, title, count: rows.length, rows }
  })
}

// The first bucket worth showing: urgent, else needs a reply, else whatever has mail.
export function firstBucket(list) {
  return (list.find((b) => b.id === 'urgent' && b.count) || list.find((b) => b.id === 'needs_reply' && b.count) || list.find((b) => b.count) || list[0])?.id || 'urgent'
}

// "3 h ago" from the hub's age_hours.
export function ageText(hours) {
  const h = Number(hours)
  if (!Number.isFinite(h) || h < 0) return ''
  if (h < 1) return 'under an hour ago'
  if (h < 24) return `${Math.floor(h)} h ago`
  return `${Math.floor(h / 24)} d ago`
}

// "From Dr. Lee, 2 messages, unread" for the row's second line and screen readers.
export function rowSummary(r) {
  const parts = [`From ${r.sender || r.sender_addr || 'unknown'}`]
  if (Number.isInteger(r.count) && r.count > 1) parts.push(`${r.count} messages`)
  if (r.unread) parts.push('unread')
  if (r.has_attachments) parts.push('attachment')
  return parts.join(', ')
}

// Plain summary line for the header: "2 urgent, 1 needs a reply".
export function headline(list) {
  const get = (id) => list.find((b) => b.id === id)?.count || 0
  const parts = []
  if (get('urgent')) parts.push(`${get('urgent')} urgent`)
  if (get('needs_reply')) parts.push(`${get('needs_reply')} ${get('needs_reply') === 1 ? 'needs' : 'need'} a reply`)
  return parts.join(', ') || 'Nothing urgent'
}

export const draftTone = (s) => (s === 'failed' ? 'fail' : s === 'sent' ? 'ok' : s === 'discarded' ? 'plain' : 'warn')
export const canDiscard = (d) => Boolean(d) && typeof d.id === 'string' && ['draft', 'pushed', 'failed'].includes(d.status)
