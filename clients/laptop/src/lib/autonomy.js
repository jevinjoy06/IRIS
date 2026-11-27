// Autonomy model shared by the panel and the store (hub/autonomy/api_autonomy.py is the source of truth).
// Pure functions only, so they run under `node --test`.

export const LEVELS = [
  { id: 'L0', name: 'Observe', note: 'Reads for context, never proposes actions here.' },
  { id: 'L1', name: 'Suggest', note: 'Proposes with a card. Nothing runs until you accept.' },
  { id: 'L2', name: 'Ask first', note: 'Plans and starts, but asks before every side effect.' },
  { id: 'L3', name: 'Act and report', note: 'Runs without asking, tells you afterwards.' },
]

// Display text per hub domain id. Unknown ids (new hub domains, mcp:*) fall back to the id itself.
const DOMAIN_TEXT = {
  observe: ['Observe', 'Read-only tools and commands'],
  notify: ['Notify', 'Cards, speech, timers'],
  desktop: ['Desktop', 'Open apps, focus windows, media'],
  files_scratch: ['Scratch files', 'Write to temporary and download folders'],
  files_user: ['Your files', 'Move, copy and write your own files'],
  exec: ['Commands', 'Shell and Python that change things'],
  web: ['Web', 'Fetch, browse, screenshots'],
  memory: ['Memory', 'Saving facts and procedures'],
  automation: ['Automation', 'Schedules, goals, trigger rules'],
  home_control: ['Home controls', 'Lights, climate, scenes'],
  destructive: ['Deleting', 'Always asks you each time'],
  outbound: ['Sending as you', 'Always asks you each time'],
  spend: ['Spending', 'Always asks you each time'],
  home_security: ['Home security', 'Locks, alarm, garage, cameras. Always asks you, in person'],
}

export const domainLabel = (id) => DOMAIN_TEXT[id]?.[0] ?? String(id)
export const domainNote = (id) => DOMAIN_TEXT[id]?.[1] ?? ''

const idx = (l) => LEVELS.findIndex((x) => x.id === l)

// Highest level the hub accepts for this domain row ({max} comes from the hub; risky rows cap at L2).
export const maxLevel = (domain) => (idx(domain?.max) >= 0 ? domain.max : domain?.risky ? 'L2' : 'L3')

// Never above the cap; unknown input falls back to the safest level.
export function clampLevel(domain, level) {
  if (idx(level) < 0) return 'L0'
  return idx(level) > idx(maxLevel(domain)) ? maxLevel(domain) : level
}

// ---- tainted text ----------------------------------------------------------------------------------------------
// Anything that may have come from an email, web page or file is shown as inert text: control and bidi-override
// characters are removed, the length is bounded, and the UI renders it in a <pre> (no links, no markdown).
const UNSAFE = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F​-‏‪-‮⁦-⁩﻿]/g
export function plainText(value, max = 400) {
  const s = typeof value === 'string' ? value : value == null ? '' : JSON.stringify(value)
  const clean = s.replace(UNSAFE, '')
  return clean.length > max ? `${clean.slice(0, max)}...` : clean
}

// One audit row as a short human line plus an inert detail string.
export function describeAudit(row) {
  const r = row || {}
  const what = String(r.action || 'event').replace(/^intent:/, 'about to ').replace(/^result:/, 'finished ').replace(/[._]/g, ' ')
  const who = r.actor === 'user' ? 'You' : r.actor === 'iris' ? 'IRIS' : 'System'
  const detail = r.detail && Object.keys(r.detail).length ? plainText(r.detail, 300) : ''
  return {
    key: r.seq ?? `${r.ts}-${r.action}`,
    ts: String(r.ts || '').replace('T', ' ').slice(0, 16),
    line: plainText(`${who}: ${what}${r.object_id ? ` ${r.object_id}` : ''}`, 160),
    decision: r.decision || '',
    tainted: !!r.taint && r.taint !== 'none',
    detail,
  }
}

// ---- hub state --------------------------------------------------------------------------------------------------
export function normalizeState(data) {
  const d = data && typeof data === 'object' ? data : {}
  return {
    paused: !!d.paused?.paused,
    byEnv: !!d.paused?.by_env,
    domains: Array.isArray(d.domains) ? d.domains.filter((x) => x && typeof x.id === 'string') : [],
    grants: Array.isArray(d.grants) ? d.grants : [],
    executor: { enabled: !!d.executor?.enabled, byEnv: !!d.executor?.by_env },
  }
}

export const grantSentence = (g) => plainText(g?.note || `${g?.tool || 'tool'} (${g?.domain || 'domain'})`, 160)
export const grantMeta = (g) =>
  `${g.domain} · ${g.device && g.device !== '*' ? g.device : 'any device'}${g.expires_at ? ` · expires ${String(g.expires_at).slice(0, 10)}` : ''}${g.uses_today != null ? ` · used ${g.uses_today} today` : ''}`

// ---- refresh WS types (R17 adds every slice up front; R18+ render them) ------------------------------------------
// Bus payloads from the hub may arrive without a `type` (events.publish sends the dict as is), so the client
// infers one from the payload shape when it is missing.
export const AUTONOMY_TYPES = ['autonomy', 'goal', 'goals', 'approval', 'approvals', 'approval_result', 'digest', 'quarantine', 'undo', 'side_effect']

export function inferType(msg) {
  if (!msg || typeof msg !== 'object') return null
  if (typeof msg.type === 'string') return msg.type
  if (msg.goal) return 'goal'
  if (msg.side_effect) return 'side_effect'
  if (msg.approval) return 'approval'
  if ('paused' in msg || msg.presence) return 'autonomy'
  return null
}

export function initialSlices() {
  return {
    autonomy: { paused: false, byEnv: false, rev: 0 }, // rev bumps on any autonomy event so the panel refetches
    goals: [], // [{ id, title, status, wait_kind, progress, next_run_at }] newest first
    approvals: [], // pending approvals (cards are tainted: render through plainText)
    digest: null, // latest digest { id, ts, sections }
    quarantine: [], // memory items waiting for promotion
    undo: null, // { id, text, expires_at } the current undo window
  }
}

const cap = (arr, n = 100) => arr.slice(0, n)
const upsert = (list, item) => (item && item.id != null ? [item, ...list.filter((x) => x.id !== item.id)] : list)

// Pure reducer: state slices + one hub message -> next slices (same object when nothing applies).
export function applyAutonomyMessage(slices, msg) {
  switch (inferType(msg)) {
    case 'autonomy':
      return { ...slices, autonomy: { paused: 'paused' in msg ? !!msg.paused : slices.autonomy.paused, byEnv: !!msg.by_env, rev: slices.autonomy.rev + 1 } }
    case 'goal':
      return { ...slices, goals: cap(upsert(slices.goals, msg.goal)) }
    case 'goals':
      return Array.isArray(msg.goals) ? { ...slices, goals: cap(msg.goals) } : slices
    case 'approval':
      if (!msg.approval) return slices
      return { ...slices, approvals: cap(msg.approval.status && msg.approval.status !== 'pending' ? slices.approvals.filter((a) => a.id !== msg.approval.id) : upsert(slices.approvals, msg.approval)) }
    case 'approvals':
      return Array.isArray(msg.approvals) ? { ...slices, approvals: cap(msg.approvals) } : slices
    case 'approval_result':
      return msg.ok && msg.id ? { ...slices, approvals: slices.approvals.filter((a) => a.id !== msg.id) } : slices
    case 'digest':
      return msg.digest ? { ...slices, digest: msg.digest } : slices
    case 'quarantine':
      if (Array.isArray(msg.items)) return { ...slices, quarantine: cap(msg.items) }
      if (msg.item) return { ...slices, quarantine: cap(msg.item.status && msg.item.status !== 'pending' ? slices.quarantine.filter((x) => x.id !== msg.item.id) : upsert(slices.quarantine, msg.item)) }
      return slices
    case 'undo':
      return { ...slices, undo: msg.undo || null }
    default:
      return slices
  }
}
