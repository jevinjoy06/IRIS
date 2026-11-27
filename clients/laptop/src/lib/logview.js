// Pure logic for the Log view: filtering, task grouping, headlines, live-tail
// bookkeeping and markdown formatting. No React, no fetch: node-tested.
//
// A transcript (GET /api/log/sessions/{id}) is a flat, chronological `items`
// list of four types: user, assistant, tool (call + result merged) and event
// (task lifecycle, plan, thoughts, retry/fallback, confirmation, proactive).

export const FILTERS = [
  { id: 'messages', label: 'Messages' },
  { id: 'tools', label: '+ Tools' },
  { id: 'all', label: '+ Thoughts' },
  { id: 'permissions', label: 'Permission prompts' },
  { id: 'errors', label: 'Errors only' },
]

// Events that explain what happened to the work (kept at the "+ Tools" level).
const STRUCTURAL_TAGS = new Set(['task_started', 'task_finished', 'confirmation', 'permission', 'retry', 'fallback'])

// How loudly an item should be flagged: 'error' | 'warn' | null.
export function flagOf(item) {
  if (!item) return null
  if (item.type === 'tool') {
    if (item.declined) return 'warn'
    if (item.ok === false) return 'error'
    return null
  }
  if (item.type === 'event') return item.level === 'error' ? 'error' : item.level === 'warn' ? 'warn' : null
  if (item.type === 'assistant' && item.interrupted) return 'warn'
  return null
}

export function filterItems(items, mode = 'tools') {
  const list = Array.isArray(items) ? items : []
  switch (mode) {
    case 'messages':
      return list.filter((i) => i.type === 'user' || i.type === 'assistant')
    case 'tools':
      return list.filter(
        (i) => i.type === 'user' || i.type === 'assistant' || i.type === 'tool' || (i.type === 'event' && STRUCTURAL_TAGS.has(i.tag)),
      )
    case 'permissions':
      return list.filter((i) => i.type === 'event' && (i.tag === 'permission' || i.tag === 'confirmation'))
    case 'errors':
      return list.filter((i) => flagOf(i) !== null)
    default:
      return list
  }
}

// Messages stand alone; everything between task_started and task_finished
// (including confirmations that carry no task id) is folded into one block, so
// the timeline reads "you asked / IRIS worked on this / IRIS answered".
// Returns blocks: { kind: 'message', item } | { kind: 'task', id, goal, outcome, level, items, startedAt, endedAt }
// | { kind: 'loose', items } for system items outside any task.
export function groupItems(items) {
  const blocks = []
  let open = null
  let loose = null
  const flush = () => {
    if (loose) blocks.push(loose)
    loose = null
  }
  for (const it of items) {
    if (it.type === 'user' || it.type === 'assistant') {
      flush()
      blocks.push({ kind: 'message', item: it })
      continue
    }
    if (it.type === 'event' && it.tag === 'task_started') {
      flush()
      if (open) blocks.push(open)
      open = { kind: 'task', id: it.task_id || `t${it.seq}`, goal: it.title, outcome: null, level: 'info', items: [it], startedAt: it.ts, endedAt: null }
      continue
    }
    if (open) {
      open.items.push(it)
      if (it.type === 'event' && it.tag === 'task_finished') {
        open.outcome = it.outcome || null
        open.level = it.level || 'info'
        open.endedAt = it.ts
        blocks.push(open)
        open = null
      }
      continue
    }
    if (!loose) loose = { kind: 'loose', items: [] }
    loose.items.push(it)
  }
  flush()
  if (open) blocks.push(open) // task still running (or interrupted without a finish row)
  return blocks
}

// After filtering, drop task blocks that ended up with nothing visible but the frame.
export function visibleBlocks(items, mode) {
  const kept = filterItems(items, mode)
  return groupItems(kept).filter((b) => b.kind !== 'task' || b.items.length > 0)
}

export function fmtSeconds(s) {
  if (s == null || Number.isNaN(Number(s))) return ''
  const n = Number(s)
  if (n >= 600) return `${Math.floor(n / 60)}m ${Math.round(n % 60)}s`
  return `${n.toFixed(1)} s`
}

// "execute_command · failed · 30.0 s timeout"
export function toolHeadline(item) {
  const bits = [item.tool || 'tool']
  const status = item.declined ? 'declined' : item.ok === false ? 'failed' : item.ok === true ? 'ok' : 'no result'
  bits.push(status)
  const d = fmtSeconds(item.duration_s)
  const timedOut = item.ok === false && /time(d)? ?out/i.test(`${item.summary || ''} ${item.result || ''}`)
  if (d) bits.push(timedOut ? `${d} timeout` : d)
  else if (timedOut) bits.push('timeout')
  if (item.ok === false && !item.declined && !timedOut && item.summary) bits.push(clip(item.summary, 70))
  return bits.join(' · ')
}

export function clip(text, n) {
  const t = String(text ?? '').replace(/\s+/g, ' ').trim()
  return t.length <= n ? t : `${t.slice(0, n - 1).trimEnd()}…`
}

export function prettyJson(text) {
  try {
    return JSON.stringify(JSON.parse(text), null, 2)
  } catch {
    return String(text ?? '')
  }
}

export function argsLine(args) {
  const entries = Object.entries(args || {})
  if (!entries.length) return ''
  return entries
    .slice(0, 3)
    .map(([k, v]) => `${k}=${clip(typeof v === 'string' ? v : JSON.stringify(v), 48)}`)
    .join('  ')
}

// ---- session list ----------------------------------------------------------

export const OUTCOME_DOT = {
  done: 'bg-st-ok',
  partial: 'bg-st-acting',
  declined: 'bg-tx-3',
  failed: 'bg-st-fail',
  cancelled: 'bg-tx-3',
  timed_out: 'bg-tx-3',
  running: 'bg-st-idle',
}

// [{ outcome, count }] in a stable, severity-first order, for the list's dots.
export function outcomeDots(outcomes) {
  const order = ['failed', 'timed_out', 'partial', 'declined', 'cancelled', 'running', 'done']
  return order.filter((o) => outcomes?.[o] > 0).map((o) => ({ outcome: o, count: outcomes[o] }))
}

export function sessionTitle(s) {
  return s?.label || clip(s?.preview, 60) || 'Untitled conversation'
}

// "Today" / "Yesterday" / "Mon 17 Nov" for list section headings.
export function dayLabel(ts, now = Date.now()) {
  const t = typeof ts === 'number' ? ts : Date.parse(ts)
  if (!t) return 'Earlier'
  const day = (ms) => {
    const d = new Date(ms)
    return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  }
  const diff = Math.round((day(now) - day(t)) / 86400000)
  if (diff <= 0) return 'Today'
  if (diff === 1) return 'Yesterday'
  return new Date(t).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' })
}

export function groupSessionsByDay(sessions, now = Date.now()) {
  const groups = []
  for (const s of sessions || []) {
    const label = dayLabel(s.last_active || s.started_at, now)
    const last = groups[groups.length - 1]
    if (last && last.label === label) last.sessions.push(s)
    else groups.push({ label, sessions: [s] })
  }
  return groups
}

export function fmtClock(ts) {
  const t = Date.parse(ts)
  if (!t) return ''
  return new Date(t).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

export function fmtSpan(seconds) {
  const s = Number(seconds)
  if (!Number.isFinite(s) || s < 1) return ''
  if (s < 90) return `${Math.round(s)}s`
  if (s < 5400) return `${Math.round(s / 60)}m`
  return `${(s / 3600).toFixed(1)}h`
}

// ---- live tail -------------------------------------------------------------

// Fold a /api/log/tail response into follow state. `touched` is the set of
// session ids that saw new records; `latest` is the newest session on the hub.
export function applyTail(prev, tail) {
  const items = Array.isArray(tail?.items) ? tail.items : []
  const touched = new Set(items.map((i) => i.session_id).filter(Boolean))
  return {
    cursor: tail?.cursor ?? prev?.cursor ?? null,
    latest: tail?.latest_session_id ?? prev?.latest ?? null,
    touched,
    changed: items.length > 0 && !!prev?.cursor, // first poll just seeds the cursor
  }
}

// Which session the live toggle should show: the newest, if anything new landed.
export function followTarget(state, currentId) {
  if (!state?.changed) return { id: currentId, reload: false, switched: false }
  const id = state.latest || currentId
  const switched = !!id && id !== currentId
  return { id, switched, reload: switched || (!!currentId && state.touched.has(currentId)) }
}

// ---- markdown (used when the hub's export endpoint is unavailable) ---------

// Terminal-escape / control / bidi characters never belong in a copied or
// downloaded file (the hub already sanitises; this is the second lock).
export function cleanText(text) {
  return String(text ?? '')
    .replace(/(?:\u001b\[|\u009b)[0-?]*[ -/]*[@-~]/g, '')
    .replace(/(?:\u001b\]|\u009d)[^\u0007\u001b\u009c]*(?:\u0007|\u001b\\|\u009c)?/g, '')
    .replace(/\u001b[@-Z\\-_]/g, '')
    .replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f​-‏‪-‮⁦-⁩﻿]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`)
}

// "3 permission prompts: 2 approved, 1 denied" for the list/header; '' when none.
export function permissionSummary(p) {
  if (!p || !p.prompts) return ''
  const bits = []
  if (p.approved) bits.push(`${p.approved} approved`)
  if (p.auto_scope) bits.push(`${p.auto_scope} auto`)
  if (p.denied) bits.push(`${p.denied} denied`)
  if (p.timeout) bits.push(`${p.timeout} timed out`)
  if (p.pending) bits.push(`${p.pending} waiting`)
  return `${p.prompts} permission prompt${p.prompts === 1 ? '' : 's'}${bits.length ? `: ${bits.join(', ')}` : ''}`
}

export function toMarkdown(tr) {
  if (!tr) return ''
  const out = [`# IRIS conversation: ${tr.label || String(tr.session_id).slice(0, 8)}`, '', `- Session: \`${tr.session_id}\``, '']
  for (const it of tr.items || []) {
    const clock = fmtClock(it.ts)
    if (it.type === 'user') out.push(`**You** · ${clock}`, '', `> ${String(it.text).replace(/\n/g, '\n> ')}`, '')
    else if (it.type === 'assistant') out.push(`**IRIS** · ${clock}`, '', `> ${String(it.text).replace(/\n/g, '\n> ')}`, '')
    else if (it.type === 'tool') out.push(`- \`${clock}\` tool: **${toolHeadline(it)}**`)
    else out.push(`- \`${clock}\` ${flagOf(it) ? '[!] ' : ''}${it.tag}: ${it.title}`)
  }
  return `${cleanText(out.join('\n')).trimEnd()}\n`
}
