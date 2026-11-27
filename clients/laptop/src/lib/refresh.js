// Pure view-model logic for the autonomy refresh screens (goals, approvals, digest, quarantine, automations).
// No React, no fetch: everything here runs under `node --test`. Hub shapes: hub/autonomy/api_goals.py,
// api_approvals.py, api_quarantine.py, api_automations.py, digest.py (Composed.as_dict).
import { plainText } from './autonomy.js'
import { toolTitle } from './approval.js'

// ---- taint and the "no one-tap" rule -----------------------------------------------------------------------------
export const isTainted = (o) => !!o && !!o.taint && o.taint !== 'none' && o.taint !== ''
// Always-confirm set (plan decision 2): these are never covered by a grant or a dial level.
export const AC_RISKS = ['destructive', 'outbound', 'spend']
export const isAlwaysConfirm = (a) => !!a && (AC_RISKS.includes(a.risk) || a.domain === 'home_security' || AC_RISKS.includes(a.domain))

// The token the owner types to confirm. Approvals: the tail of the frozen args hash, so the typed text binds to
// the exact call on screen. Rules and goals: their name, or a short id tail when a name is empty.
export const hashTail = (h, n = 6) => String(h || '').replace(/[^A-Za-z0-9]/g, '').slice(-n).toLowerCase()
export const approvalToken = (a) => hashTail(a?.args_hash)

// Approval needs typing when tainted (no one-tap) or when it has no hash to show (fail closed).
export const approvalNeedsTyping = (a) => isTainted(a) || !approvalToken(a)
export function approvalCanSubmit(a, typed) {
  if (!approvalNeedsTyping(a)) return true
  const t = approvalToken(a)
  return !!t && String(typed || '').trim().toLowerCase() === t
}

// Rules: enabling is ALWAYS typed (the hub answers 428 without confirm_name); the name is the token.
export const ruleToken = (r) => String(r?.name ?? '')
export const ruleCanEnable = (r, typed) => !!ruleToken(r).trim() && String(typed ?? '').trim() === ruleToken(r).trim()
// A tainted or proposed rule never gets a one-tap control of any kind.
export const ruleOneTap = () => false

// Goals: accepting a proposal is a human act; tainted proposals need the typed token.
export const goalToken = (g) => String(g?.id || '').replace(/[^A-Za-z0-9]/g, '').slice(-6).toLowerCase()
export const goalAcceptNeedsTyping = (g) => isTainted(g) || g?.origin !== 'user'
export const goalCanAccept = (g, typed) => !goalAcceptNeedsTyping(g) || (!!goalToken(g) && String(typed || '').trim().toLowerCase() === goalToken(g))

// ---- admin gating ------------------------------------------------------------------------------------------------
// There is no whoami, so the client learns its scope from an admin-only read (GET /api/approvals) and from any
// write that answers 403. The server stays the enforcement point; this only decides what to show.
export function adminFromProbe(res) {
  if (!res) return null
  if (res.ok) return true
  if (res.status === 401 || res.status === 403) return false
  return null // unknown (network, 5xx, missing): do not flip
}
export const canWrite = (admin) => admin !== false

/** The pending approvals out of the probe answer, or null when the probe did not succeed (then the store is left alone).
 *  The hub pushes an approval only when one changes and sends no snapshot on connect, so Needs you reads this on load. */
export const pendingFromProbe = (res) => (res?.ok && Array.isArray(res.data?.approvals) ? res.data.approvals : null)

// ---- goals -------------------------------------------------------------------------------------------------------
export const GOAL_STATUS = {
  proposed: { label: 'Proposed', tone: 'warn', hint: 'Waiting for you to accept it' },
  active: { label: 'Active', tone: 'info', hint: '' },
  waiting: { label: 'Waiting', tone: 'plain', hint: '' },
  paused: { label: 'Paused', tone: 'plain', hint: '' },
  blocked: { label: 'Blocked', tone: 'warn', hint: 'Needs something from you' },
  done: { label: 'Done', tone: 'ok', hint: '' },
  failed: { label: 'Failed', tone: 'fail', hint: '' },
  cancelled: { label: 'Cancelled', tone: 'plain', hint: '' },
}
const WAIT_TEXT = { time: 'a set time', event: 'an event', approval: 'your approval', user: 'you' }
export const goalStatusText = (g) => {
  const s = GOAL_STATUS[g?.status] || { label: String(g?.status || 'Unknown'), tone: 'plain' }
  return g?.status === 'waiting' && g.wait_kind ? `Waiting for ${WAIT_TEXT[g.wait_kind] || 'something'}` : s.label
}
export const goalTone = (g) => (GOAL_STATUS[g?.status] || { tone: 'plain' }).tone

// Which controls make sense per status (the hub's state machine is the real authority).
export function goalActions(g) {
  switch (g?.status) {
    case 'proposed': return ['accept', 'cancel']
    case 'active': case 'waiting': case 'blocked': return ['pause', 'cancel']
    case 'paused': return ['resume', 'cancel']
    default: return []
  }
}
export const GOAL_PATCH = { accept: 'active', resume: 'active', pause: 'paused', cancel: 'cancelled' }

const BUDGETS = [
  ['max_episodes', 'episodes', 'Runs'], ['max_steps_total', 'steps', 'Steps'], ['max_actions', 'actions', 'Actions'],
  ['max_tokens', 'tokens', 'Model use'], ['max_gpu_s', 'gpu_s', 'Graphics time'],
]
// [{ key, label, used, max, pct, over }] for every budget the goal carries (missing or junk numbers are skipped).
export function budgetRows(g) {
  const b = g?.budget || {}
  const s = g?.spent || {}
  const out = []
  for (const [mk, sk, label] of BUDGETS) {
    const max = Number(b[mk])
    if (!Number.isFinite(max) || max <= 0) continue
    const used = Math.max(0, Number(s[sk]) || 0)
    out.push({ key: sk, label, used: Math.round(used), max, pct: Math.min(100, Math.round((used / max) * 100)), over: used >= max })
  }
  return out
}

const GOAL_ORDER = { blocked: 0, proposed: 1, active: 2, waiting: 3, paused: 4, done: 5, failed: 6, cancelled: 7 }
export const sortGoals = (list) => [...(Array.isArray(list) ? list : [])].sort((a, b) => (GOAL_ORDER[a?.status] ?? 9) - (GOAL_ORDER[b?.status] ?? 9))
export const goalGroups = (list) => {
  const all = sortGoals(list)
  return { open: all.filter((g) => !['done', 'failed', 'cancelled'].includes(g.status)), closed: all.filter((g) => ['done', 'failed', 'cancelled'].includes(g.status)) }
}
// Undo is offered only while the hub-provided window is open.
export const undoOpen = (u, now = Date.now()) => !!u && !!u.journal_id && (!u.until || Date.parse(u.until) > now)

// ---- approvals ---------------------------------------------------------------------------------------------------
export function approvalView(a) {
  const args = a?.args && typeof a.args === 'object' ? a.args : {}
  let argsText = ''
  try { argsText = JSON.stringify(args, null, 2) } catch { argsText = String(args) }
  return {
    id: a?.id,
    tool: plainText(a?.tool || 'unknown tool', 80),
    title: toolTitle(a?.tool),
    argsText: plainText(argsText === '{}' ? '(no arguments)' : argsText, 2000),
    hash: String(a?.args_hash || ''),
    token: approvalToken(a),
    tainted: isTainted(a),
    ac: isAlwaysConfirm(a),
    risk: a?.risk || '',
    domain: a?.domain || '',
    summary: plainText(a?.summary || '', 300),
    parked: a?.mode === 'park',
    needsTyping: approvalNeedsTyping(a),
    expires: String(a?.expires_at || '').replace('T', ' ').slice(0, 16),
    goal: a?.goal_id || '',
    source: plainText(a?.provenance?.via || a?.provenance?.source || '', 60),
  }
}
export const approvalsBatchAllowed = () => false // tainted ones are never part of a batch; v1 has no batch at all

// ---- digest ------------------------------------------------------------------------------------------------------
export const DIGEST_SECTIONS = [
  ['did', 'What I did'], ['unsure', 'What I am unsure of'], ['approval', 'Needs your approval'], ['could_not', 'What I could not do'], ['learned', 'What I learned'],
]
export function digestView(d) {
  if (!d || typeof d !== 'object') return null
  const sections = DIGEST_SECTIONS.map(([key, title]) => {
    const raw = Array.isArray(d.sections?.[key]) ? d.sections[key] : []
    return { key, title, count: d.counts?.[key] ?? raw.length, lines: raw.map((l, i) => ({ key: `${key}-${i}`, text: plainText(l?.text ?? l, 300), tainted: !!l?.tainted, ref: l?.ref || '', undo: l?.undo || null })) }
  }).filter((s) => s.lines.length > 0)
  return { id: d.id, kind: d.kind === 'morning' ? 'Morning' : 'Evening', ts: String(d.window_end || d.ts || '').replace('T', ' ').slice(0, 16), sections, empty: sections.length === 0 }
}

// ---- quarantine --------------------------------------------------------------------------------------------------
export const confidencePct = (v) => (Number.isFinite(Number(v)) && v !== null && v !== '' ? `${Math.round(Math.min(1, Math.max(0, Number(v))) * 100)}%` : 'unrated')
export function quarantineView(q) {
  return {
    id: q?.id,
    content: plainText(q?.content, 600),
    source: plainText([q?.source_kind, q?.source_ref].filter(Boolean).join(': ') || 'unknown source', 160),
    confidence: confidencePct(q?.importance),
    reason: plainText(q?.reason || '', 200),
    expires: String(q?.expires_at || '').slice(0, 10),
    tainted: isTainted(q) || true, // quarantine rows always came from an untrusted source
  }
}

// ---- automations -------------------------------------------------------------------------------------------------
export const RULE_STATUS = { proposed: ['Proposed', 'warn'], enabled: ['Enabled', 'ok'], disabled: ['Disabled', 'plain'], deleted: ['Deleted', 'plain'] }
export function ruleView(r) {
  const when = r?.cron ? `on schedule ${r.cron}` : r?.at ? `at ${r.at}` : r?.threshold ? 'when a threshold is crossed' : r?.source ? `on ${r.source} events` : ''
  const act = r?.action?.type || r?.action?.kind || (r?.goal_template ? 'start a goal' : 'notify')
  const [label, tone] = RULE_STATUS[r?.status] || [String(r?.status || 'Unknown'), 'plain']
  return { id: r?.id, name: plainText(r?.name || '(unnamed)', 120), statusLabel: label, tone, when: plainText(when, 120), act: plainText(act, 60), tainted: isTainted(r), proposed: r?.status === 'proposed', enabled: r?.status === 'enabled', origin: r?.origin || '' }
}

// ---- messages for failed writes ---------------------------------------------------------------------------------
export function writeError(res) {
  if (!res) return 'Something went wrong.'
  if (res.status === 403) return 'This device is view-only for autonomy. An admin device has to do that.'
  if (res.status === 409) return 'That item changed or was already handled. Refreshing.'
  if (res.status === 410) return 'That approval expired. IRIS will ask again if it still needs it.'
  if (res.status === 428) return 'The hub wants the exact name typed to confirm.'
  return res.error || 'The hub refused that change.'
}
