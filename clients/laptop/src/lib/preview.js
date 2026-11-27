// Readable previews for connector writes (calendar invite, email send, document write) shown on the approval card.
// The hub sends `preview` (structured) with confirm_required, or the tool's arguments as JSON in `command`.
// This is an extra layer ON TOP of the exact-arguments box, never a replacement: the raw text stays on the card
// and Allow stays gated until both it and the preview body have been scrolled to the end.

const MAX_JSON = 20000

// Printable text stays readable (any language); everything invisible or direction-changing becomes a visible token.
const ODD = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Co}\p{Cn}   -   　]/gu

// Addresses and recipients (strict): ANY non-ASCII character becomes a visible \u{XXXX} token, so a look-alike letter
// (Cyrillic a in paypal.com) can never pass for the real one. Body text keeps readable non-Latin text.
const NON_ASCII = /[^\x20-\x7E]/gu
export function showAddress(input) {
  let n = 0
  const text = String(input ?? '').replace(NON_ASCII, (ch) => {
    n += 1
    return `\\u{${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}}`
  })
  return { text, odd: n }
}

export function showText(input, { multiline = false } = {}) {
  let n = 0
  const text = String(input ?? '').replace(ODD, (ch) => {
    if (multiline && ch === '\n') return ch
    n += 1
    if (ch === '\t') return '⇥'
    if (ch === '\r') return multiline ? '' : '␍'
    return `\\u{${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}}`
  })
  return { text, odd: n }
}

const KINDS = ['calendar', 'email', 'doc']

export function kindFromTool(tool) {
  const t = String(tool || '').toLowerCase()
  if (/(event|invite|meeting|calendar)/.test(t)) return 'calendar'
  if (/(send|draft|reply|forward|mail|message)/.test(t)) return 'email'
  if (/(doc|append|page|note|sheet)/.test(t)) return 'doc'
  return null
}

// NOT used for approval previews (spoofable); kept only as a parsing helper. First JSON object in a command string ("tool_name {...}" or bare JSON). null when absent or too big.
export function argsFromCommand(command) {
  const s = String(command ?? '')
  const i = s.indexOf('{')
  if (i < 0 || s.length > MAX_JSON) return null
  try {
    const v = JSON.parse(s.slice(i))
    return v && typeof v === 'object' && !Array.isArray(v) ? v : null
  } catch {
    return null
  }
}

const first = (o, ...keys) => {
  for (const k of keys) if (o[k] !== undefined && o[k] !== null && o[k] !== '') return o[k]
  return undefined
}

export function toList(v) {
  if (v == null || v === '') return []
  const arr = Array.isArray(v) ? v : String(v).split(/[;,]/)
  return arr
    .map((x) => (x && typeof x === 'object' ? first(x, 'email', 'address', 'name') : x))
    .map((x) => String(x ?? '').trim())
    .filter(Boolean)
}

// ---- time ---------------------------------------------------------------------------------------

const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/
const HAS_ZONE = /(Z|[+-]\d{2}:?\d{2})$/i

function parseMoment(v) {
  if (v && typeof v === 'object') return parseMoment(first(v, 'dateTime', 'date', 'value'))
  if (typeof v !== 'string' && typeof v !== 'number') return null
  const s = String(v).trim()
  if (!s) return null
  if (DATE_ONLY.test(s)) {
    const [y, m, d] = s.split('-').map(Number)
    return { allDay: true, date: new Date(y, m - 1, d, 12) }
  }
  const date = new Date(s)
  if (Number.isNaN(date.getTime())) return null
  return { allDay: false, date, zoned: HAS_ZONE.test(s) || typeof v === 'number' }
}

const dayFmt = (tz) => new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', ...(tz ? { timeZone: tz } : {}) })
const timeFmt = (tz) => new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', ...(tz ? { timeZone: tz } : {}) })
const zoneName = (date, tz) => new Intl.DateTimeFormat(undefined, { timeZoneName: 'short', ...(tz ? { timeZone: tz } : {}) }).formatToParts(date).find((p) => p.type === 'timeZoneName')?.value || ''

export function userTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone
  } catch {
    return undefined
  }
}

// "Sat, 21 Nov 2026, 10:00 AM to 11:30 AM EST" in the viewer's time zone. `tz` forces a zone (tests).
export function formatWhen(start, end, tz) {
  const a = parseMoment(start)
  if (!a) return null
  const b = parseMoment(end)
  const day = dayFmt(tz)
  if (a.allDay) {
    const span = b && b.date.toDateString() !== a.date.toDateString() ? ` to ${day.format(b.date)}` : ''
    return { text: `${day.format(a.date)}${span}, all day`, note: '' }
  }
  const time = timeFmt(tz)
  const sameDay = b && day.format(b.date) === day.format(a.date)
  let text = `${day.format(a.date)}, ${time.format(a.date)}`
  if (b) text += sameDay ? ` to ${time.format(b.date)}` : ` to ${day.format(b.date)}, ${time.format(b.date)}`
  text += ` ${zoneName(a.date, tz)}`.trimEnd()
  const note = a.zoned ? '' : 'No time zone was given, so this is shown as your local time.'
  return { text, note }
}

// ---- builders -----------------------------------------------------------------------------------

function calendarPreview(a, tz) {
  const when = formatWhen(first(a, 'start', 'start_time', 'startTime', 'when'), first(a, 'end', 'end_time', 'endTime'), tz)
  const attendees = toList(first(a, 'attendees', 'invitees', 'guests', 'participants'))
  const rows = []
  const title = first(a, 'title', 'summary', 'subject', 'name')
  rows.push({ label: 'Event', value: title ?? '(no title)' })
  rows.push({ label: 'When', value: when ? when.text : first(a, 'start', 'start_time', 'when') ? String(first(a, 'start', 'start_time', 'when')) : 'No time given', note: when?.note })
  const where = first(a, 'location', 'where')
  if (where) rows.push({ label: 'Where', value: where })
  if (attendees.length) rows.push({ label: attendees.length === 1 ? 'Invites 1 person' : `Invites ${attendees.length} people`, value: attendees.join(', '), list: attendees })
  const cal = first(a, 'calendar', 'calendar_id')
  if (cal) rows.push({ label: 'Calendar', value: cal })
  return {
    kind: 'calendar',
    heading: attendees.length ? 'Calendar invitation' : 'Calendar event',
    warning: attendees.length ? `An invitation will be emailed to ${attendees.length === 1 ? 'this person' : `these ${attendees.length} people`} when you allow this.` : '',
    rows,
    body: first(a, 'description', 'notes', 'body', 'details') ? { label: 'Description', text: String(first(a, 'description', 'notes', 'body', 'details')) } : null,
  }
}

function emailPreview(a) {
  const to = toList(first(a, 'to', 'recipients', 'recipient'))
  const cc = toList(first(a, 'cc'))
  const bcc = toList(first(a, 'bcc'))
  const rows = [{ label: 'To', value: to.length ? to.join(', ') : '(no recipient)', list: to }]
  if (cc.length) rows.push({ label: 'Cc', value: cc.join(', '), list: cc })
  if (bcc.length) rows.push({ label: 'Bcc', value: bcc.join(', '), list: bcc })
  rows.push({ label: 'Subject', value: first(a, 'subject', 'title') ?? '(no subject)' })
  const atts = toList(first(a, 'attachments', 'attachment', 'files'))
  if (atts.length) rows.push({ label: 'Attachments', value: atts.join(', ') })
  const isDraft = /draft/i.test(String(first(a, 'mode', 'action') ?? ''))
  return {
    kind: 'email',
    heading: isDraft ? 'Email draft' : 'Email',
    warning: isDraft ? '' : 'This is sent as you and cannot be unsent.',
    rows,
    body: { label: 'Message', text: String(first(a, 'body', 'text', 'content', 'message') ?? '') },
  }
}

const MODES = { append: 'Add to the end', replace: 'Replace the whole document', create: 'Create a new document', insert: 'Insert' }

function docPreview(a) {
  const mode = String(first(a, 'mode', 'action', 'operation') ?? '').toLowerCase()
  const rows = [{ label: 'Document', value: first(a, 'title', 'document', 'doc', 'name', 'path', 'doc_id', 'id') ?? '(unnamed)' }]
  if (mode) rows.push({ label: 'Change', value: MODES[mode] || mode })
  return {
    kind: 'doc',
    heading: 'Document change',
    warning: mode === 'replace' ? 'This overwrites what is in the document now.' : '',
    rows,
    body: { label: 'Text to write', text: String(first(a, 'text', 'body', 'content', 'markdown') ?? '') },
  }
}

// Build the readable preview for a confirmation, or null when there is nothing structured to show.
export function connectorPreview(c, tz) {
  const raw = c?.preview && typeof c.preview === 'object' ? c.preview : null
  // Only the hub's structured, server-built `preview` is trusted. The free-text `command` can carry
  // model-controlled text, so it is never parsed into the readable card (the exact command is still shown).
  const args = raw
  if (!args) return null
  const kind = KINDS.includes(raw?.kind) ? raw.kind : kindFromTool(c?.tool)
  if (!kind) return null
  const out = kind === 'calendar' ? calendarPreview(args, tz) : kind === 'email' ? emailPreview(args) : docPreview(args)
  out.account = String(first(args, 'account', 'from') ?? '')
  return out
}
