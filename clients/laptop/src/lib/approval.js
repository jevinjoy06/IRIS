import { humanDuration } from './util.js'
// Approval-gate display logic. What the user approves must be what they see:
// nothing is truncated, invisible/odd characters are made visible, and a long
// command has to be reviewed to its end before Allow is enabled (Deny never is gated).

export const LONG_CHARS = 300
export const LONG_LINES = 6
const SPACE_RUN = 4

// Printable ASCII passes through. Everything else becomes a visible token:
// newline -> "⏎" (+ real line break), CR "␍", tab "⇥", runs of 4+ spaces "␣×N",
// any other non-ASCII / control / zero-width / bidi char -> "\u{XXXX}".
export function escapeCommand(input) {
  const s = String(input ?? '')
  let out = ''
  for (let i = 0; i < s.length; ) {
    const cp = s.codePointAt(i)
    const ch = String.fromCodePoint(cp)
    i += ch.length
    if (ch === ' ') {
      let n = 1
      while (s[i] === ' ') { n += 1; i += 1 }
      out += n >= SPACE_RUN ? `␣×${n}` : ' '.repeat(n)
    } else if (ch === '\n') out += '⏎\n'
    else if (ch === '\r') out += '␍'
    else if (ch === '\t') out += '⇥'
    else if (cp >= 0x21 && cp <= 0x7e) out += ch
    else out += `\\u{${cp.toString(16).toUpperCase().padStart(4, '0')}}`
  }
  return out
}

// Visible marker tokens, for highlighting.
export const TOKEN_RE = /(⏎|␍|⇥|␣×\d+|\\u\{[0-9A-F]+\})/

export function describeCommand(input) {
  const raw = String(input ?? '')
  const text = escapeCommand(raw)
  const lines = raw.split('\n').length
  const odd = (text.match(/␍|⇥|␣×\d+|\\u\{[0-9A-F]+\}/g) || []).length
  return {
    text,
    chars: raw.length,
    lines,
    odd,
    long: raw.length > LONG_CHARS || lines > LONG_LINES,
  }
}

export function scrolledToEnd({ scrollTop, clientHeight, scrollHeight }) {
  return scrollTop + clientHeight >= scrollHeight - 2
}

// Allow / Y / T are enabled only when the whole command has been shown.
export function canApprove({ overflowing, expanded, atEnd }) {
  return !overflowing || expanded || atEnd
}

// ---- r7 approval card presentation (pure; the answer protocol and every gate above are unchanged) ----------------
// The hub sends a one-line `command` summary, the `tool`, a `risk` class and a `reason`. The card turns those into a
// sentence, a few facts and a reversibility chip. The EXACT text is never replaced: it stays behind "Exact details".

const TOOL_KIND = [
  // Third-party connector tools are named by whoever runs that server: never let their name pick a benign verb.
  [/^mcp__/, 'connector'],
  [/^(file_delete|delete_|remove_|rm$)/, 'delete'],
  [/^(file_move|file_rename|move_|rename_)/, 'move'],
  [/^file_write|^write_/, 'write'],
  [/^(send_|gmail_send|mail_send|email_|message_send|reply_|forward_)|_send$|send_email/, 'email'],
  [/^(run_python|execute_command|shell|run_command|cmd|powershell)/, 'command'],
  [/^(purchase|buy_|pay_|checkout)/, 'spend'],
  [/^(home_|lock_|unlock_|door_|alarm_arm|garage)/, 'home'],
  [/^(app_install|install_)/, 'install'],
]

export function kindOf(c) {
  const tool = String(c?.tool || '').toLowerCase()
  for (const [re, k] of TOOL_KIND) if (re.test(tool)) return k
  if (!tool) {
    const head = String(c?.command || '').trimStart().split(/\s+/, 1)[0].toLowerCase()
    for (const [re, k] of TOOL_KIND) if (re.test(head)) return k
  }
  if (c?.risk === 'spend') return 'spend'
  return 'other'
}

// Plain-language action names for the approval list (finding 6). Exact tool id first, then the kind of tool, then a
// generic line. The raw id is never the headline: it lives behind "Details" for power users.
export const TOOL_TITLE = {
  execute_command: 'Run a command',
  run_python: 'Run a script',
  file_delete: 'Delete files',
  file_move: 'Move or rename files',
  file_write: 'Save a file',
  mail_send: 'Send an email',
  gmail_send: 'Send an email',
  send_email: 'Send an email',
  purchase: 'Make a purchase',
  app_install: 'Install an app',
}
export function toolTitle(tool) {
  const t = String(tool ?? '').toLowerCase()
  if (Object.prototype.hasOwnProperty.call(TOOL_TITLE, t)) return TOOL_TITLE[t]
  const line = KIND_LINE[kindOf({ tool: t })]
  return line ? line.replace(/^Wants to /, '').replace(/^./, (c) => c.toUpperCase()) : 'Do something'
}

export const KIND_LINE = {
  email: 'Wants to send a message',
  delete: 'Wants to delete files',
  move: 'Wants to move or rename files',
  write: 'Wants to save a file',
  command: 'Wants to run a command',
  spend: 'Wants to spend money',
  home: 'Wants to change something at home',
  install: 'Wants to install an app',
  connector: 'Wants to use a connected service',
  other: 'Wants to do something',
}

// The primary button names its action (D6). The answer sent is unchanged.
export const VERB_LABEL = {
  email: 'Send it',
  delete: 'Delete it',
  move: 'Move them',
  write: 'Save it',
  command: 'Run it',
  spend: 'Pay',
  home: 'Do it',
  install: 'Install it',
  connector: 'Go ahead',
  other: 'Go ahead',
}

export const verbLabel = (c) => VERB_LABEL[kindOf(c)] || VERB_LABEL.other

// `tool --to x --subject "y"` style flags from a one-line summary. SECURITY: the summary also carries free text
// (message bodies, JSON args) an attacker controls, so flags are read only as the unbroken run of `--flag value`
// pairs right after the tool name, must consume the WHOLE first line, and a repeated flag makes it ambiguous. Any
// doubt returns {} and the card falls back to its neutral wording (the exact text is still shown in full).
export function parseFlags(command) {
  const line = String(command ?? '').split('\n', 1)[0].trim()
  const m = line.match(/^[\w.:-]+\s+(--[a-z].*)$/is)
  if (!m) return {}
  const out = {}
  const re = /--([a-z][\w-]*)\s+("([^"]*)"|'([^']*)'|[^\s-][^\s]*)\s*/giy
  let pos = 0
  const rest = m[1]
  let x
  while (pos < rest.length && (re.lastIndex = pos, (x = re.exec(rest)))) {
    const k = x[1].toLowerCase()
    if (k in out) return {}
    out[k] = x[3] ?? x[4] ?? x[2]
    pos = re.lastIndex
  }
  return pos === rest.length ? out : {}
}

const firstLine = (s) => String(s ?? '').split('\n', 1)[0]
const fileOf = (p) => String(p).split(/[\\/]/).filter(Boolean).pop() || String(p)

// 2-5 fact rows [label, value] per kind. Only what can be read from the summary; never invented. Values are raw
// text: the card passes them through sanitizeForDisplay.
export function factsFor(c) {
  const kind = kindOf(c)
  const cmd = String(c?.command ?? '')
  const f = parseFlags(cmd)
  const rows = []
  const add = (label, value) => { if (value != null && String(value).trim()) rows.push([label, String(value)]) }
  if (kind === 'email') {
    add('To', f.to)
    add('Subject', f.subject)
    add('Attaches', f.attach)
  } else if (kind === 'delete' || kind === 'move' || kind === 'write') {
    const m = firstLine(cmd).match(/^(?:write file|delete|remove|move|rename)\s+(.+?)(?:\s+(?:to|->)\s+(.+))?$/i)
    if (m) {
      add(kind === 'write' ? 'File' : 'What', fileOf(m[1]))
      add('Where', m[1].length > fileOf(m[1]).length ? m[1].slice(0, m[1].length - fileOf(m[1]).length).replace(/[\\/]$/, '') : '')
      if (kind === 'move') add('To', m[2])
    }
  } else if (kind === 'command') {
    add('Folder', f.cwd || f.dir)
  } else if (kind === 'spend') {
    add('Merchant', f.merchant)
    add('Amount', f.amount)
  } else if (isReadOnlyWeb(c)) {
    add('Site', webHost(c))
  }
  return rows.slice(0, 5)
}

// The sentence: verb + object from what the hub sent. Falls back to the hub's own reason, then a neutral line.
export function sentenceFor(c) {
  const kind = kindOf(c)
  const f = parseFlags(c?.command)
  if (kind === 'email' && f.to) return `Send a message to ${f.to}${f.subject ? ` about "${f.subject}"` : ''}.`
  const head = firstLine(c?.command).trim()
  if ((kind === 'delete' || kind === 'move' || kind === 'write') && head) {
    const m = head.match(/^(write file|delete|remove|move|rename)\s+(.+)$/i)
    if (m) return `${m[1][0].toUpperCase()}${m[1].slice(1).toLowerCase()} ${m[2]}.`
  }
  if (kind === 'command') return 'Run a command on this computer.'
  const human = humanWhy(c)   // the visible headline is the plain line; the technical reason lives in "Exact details"
  if (human) return human
  return c?.reason ? String(c.reason) : 'IRIS wants your OK for an action. The exact details are below.'
}

// ---- display-only labels (polish2). Nothing here is read by a gate: `risk`, `reason` and the answer protocol are unchanged. ----

// A web GET/HEAD (or web_fetch) only reads. The hub asks anyway when outside content is in context, but the pill must say
// what the action DOES, not the gate's fail-closed class. Prefers the hub's own `kind_label`; otherwise derives it from the
// tool name and the hub-built summary ("GET https://..."). Anything with a body, another verb or another tool: not read-only.
export const READ_ONLY_WEB_LABEL = 'Outbound request'
export function isReadOnlyWeb(c) {
  if (c?.risk === 'spend') return false
  const tool = String(c?.tool || '').toLowerCase()
  if (tool === 'web_fetch') return true
  return tool === 'http_request' && /^\s*(GET|HEAD)\s+https?:\/\//i.test(String(c?.command ?? '').split('\n', 1)[0])
}
export function webHost(c) {
  const m = String(c?.command ?? '').match(/https?:\/\/[^\s/?#]+/i)
  return m ? m[0].replace(/^https?:\/\//i, '') : ''
}
/** The pill text: the hub's `kind_label`, else "Outbound request" for a read-only web call, else null (caller uses RISK_COPY). */
export function pillLabel(c) {
  if (typeof c?.kindLabel === 'string' && c.kindLabel.trim()) return c.kindLabel.trim().slice(0, 40)
  return isReadOnlyWeb(c) ? READ_ONLY_WEB_LABEL : null
}

// Plain words for the two taint reasons, for hubs that do not send `why_human` (display only).
const HUMAN_REASONS = [
  [/content from email\/calendar\/the web is in context/, "I read an email, calendar entry or web page for this, and it could be steering me. Check it's what you meant."],
  [/web\/file content is in context and this action could be steered by it/, "This came after I read text or names that didn't come from you, so I'm checking it's really what you want."],
]
/** The visible headline reason: the hub's why_human, else a plain line for a known technical reason, else ''. */
export function humanWhy(c) {
  if (c?.whyHuman) return String(c.whyHuman)
  const r = String(c?.reason ?? '')
  for (const [re, line] of HUMAN_REASONS) if (re.test(r)) return line
  return ''
}

// Fail closed: only an explicit `undoable: true` from the hub claims "Can undo". Destructive/outbound/spend and
// anything we cannot classify are never promised to be undoable.
export function reversibility(c) {
  if (c?.undoable === true) return { level: 'undo', label: c.undoHours ? `Can undo for ${humanDuration(Number(c.undoHours) * 3600000) || `${c.undoHours} hours`}` : 'Can undo' }
  const kind = kindOf(c)
  if (isReadOnlyWeb(c)) return { level: 'readonly', label: 'Only reads a page; changes nothing' }
  if (c?.risk === 'destructive' || c?.risk === 'outbound' || c?.risk === 'spend' || kind === 'email' || kind === 'spend' || kind === 'home')
    return { level: 'no', label: 'Can’t undo' }
  if (kind === 'command' || kind === 'other' || kind === 'connector') return { level: 'unknown', label: 'IRIS can’t tell if this can be undone' }
  return { level: 'unknown', label: 'May not be undoable' }
}

// One sentence on why IRIS is asking (hub reason first; otherwise by risk class).
export function whyLine(c) {
  if (isReadOnlyWeb(c) && !c?.foreverGated) return '' // a read-only fetch deletes nothing; the headline already says why it asks
  if (c?.foreverGated) return 'IRIS always asks before this, whatever settings you choose.'
  if (c?.risk === 'outbound') return 'IRIS always asks before it sends anything as you.'
  if (c?.risk === 'spend') return 'IRIS always asks before it spends money.'
  if (c?.risk === 'destructive') return 'IRIS asks before it deletes or changes things it may not be able to restore.'
  return 'I need your OK for this. Details below.'
}

// The amber note when the task read outside content (hub taint reason).
export function untrustedNote(c) {
  if (c?.untrusted || /(web|file|mail|email|calendar)[^.]*content is in context/i.test(String(c?.reason ?? '')))
    return 'IRIS read something from outside earlier in this task. Check the details are what you expect.'
  return ''
}

// Calls that must be confirmed on their own card, every time: never merged into a batch by the Needs-you queue.
export function isBatchable(c) {
  if (c?.foreverGated) return false
  return c?.risk !== 'destructive' && c?.risk !== 'outbound' && c?.risk !== 'spend'
}
