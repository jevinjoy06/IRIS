// Batched approval cards (R2-03 M2 mail batch send / push, R2-05 A2 week plan): ONE card, every row shown in full with a
// tick box, and the owner's answer names the ticked rows. Only the hub's structured, server-built `preview` is trusted
// (`verified: true`, kind mail_batch | plan_batch); the free-text command is never parsed. Ticks can only NARROW what
// the card showed: the hub ignores ids it did not list and never sends an unticked row.

export const BATCH_KINDS = ['mail_batch', 'plan_batch']
const MAX_ROWS = 20
const str = (v, n = 20000) => String(v ?? '').slice(0, n)
const list = (v) => (Array.isArray(v) ? v.map((x) => str(x, 254)).filter(Boolean).slice(0, 20) : [])

function mailRow(r) {
  const lines = [{ label: 'To', value: list(r.plan_to?.length ? r.plan_to : r.to).join(', ') }]
  if (list(r.cc).length) lines.push({ label: 'Cc', value: list(r.cc).join(', ') })
  lines.push({ label: 'Subject', value: str(r.plan_subject || r.subject, 300) })
  for (const w of Array.isArray(r.warnings) ? r.warnings.slice(0, 3) : []) lines.push({ label: 'Note', value: str(w, 300) })
  const note = r.verified === false ? 'This recipient has not written to you; it cannot be part of a batch.' : ''
  return { id: str(r.id, 64), title: str(r.subject, 300), lines, body: str(r.body), hash: str(r.hash, 64).slice(0, 12),
    tag: `${str(r.kind, 10)} - ${str(r.provider, 10)}`, note }
}

function planRow(r) {
  return { id: str(r.id, 64), title: str(r.title, 300), lines: [{ label: 'When', value: str(r.when, 80) },
    { label: 'Length', value: `${Number(r.minutes) || 0} min` }], body: '', hash: '', tag: 'calendar', note: '' }
}

// null when the card is not a batch card (or carries nothing to tick).
export function batchPreview(c) {
  const p = c?.preview && typeof c.preview === 'object' ? c.preview : null
  if (!p || p.verified !== true || !BATCH_KINDS.includes(p.kind) || !Array.isArray(p.rows)) return null
  const seen = new Set()
  const rows = p.rows.filter((r) => r && typeof r === 'object' && r.id).slice(0, MAX_ROWS)
    .map((r) => (p.kind === 'mail_batch' ? mailRow(r) : planRow(r))).filter((r) => r.id && !seen.has(r.id) && seen.add(r.id))
  if (!rows.length) return null
  const verb = p.kind === 'mail_batch' ? (p.action === 'send' ? 'Send' : 'Save draft') : 'Add'
  return { kind: p.kind, action: str(p.action, 12), verb, rows, truncated: p.rows.length > MAX_ROWS || rows.length < p.rows.length } // a row that could not be shown (no id, repeated id) also blocks Allow
}

// Ids the owner left ticked, in card order. `off` is a Set of unticked ids.
export function tickedIds(rows, off) {
  return rows.filter((r) => !off.has(r.id)).map((r) => r.id)
}

export function toggled(off, id) {
  const next = new Set(off)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  return next
}

// Text on the Allow button.
export function allowLabel(preview, ticked, total) {
  if (!ticked) return 'Nothing ticked'
  const n = ticked === total ? ticked : total // "1 of 2 emails": the noun follows the larger number
  const noun = preview.kind === 'mail_batch' ? (n === 1 ? 'email' : 'emails') : n === 1 ? 'block' : 'blocks'
  const part = ticked === total ? `${ticked}` : `${ticked} of ${total}`
  return `${preview.verb} ${part} ${noun}`
}

// Everything the owner is shown in the rows: when it changes under the same request id the ticks start over.
export const batchFingerprint = (batch) => JSON.stringify([batch.kind, batch.action, batch.truncated, batch.rows])
