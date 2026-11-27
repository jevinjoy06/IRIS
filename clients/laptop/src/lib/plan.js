// Plan card (lane P, P6): ONE approval for a whole multi-step plan. Pure logic, no DOM, unit tested.
//
// Trust: only the hub's structured `plan` block on a `confirm_required` of kind 'plan' is used; the free-text
// `command` is the fallback an OLD client shows and is never parsed here. Everything model-written (goal, notes,
// summaries, full args) is shown as fenced text through showText/sanitizeForDisplay by the component. Coverage badges
// come from the hub, never inferred. Ticks can only NARROW: the hub ignores ids it did not list, and rows that carry
// no tick box (free / asks) are never sendable.

export const TTL_OPTIONS = [5, 15, 60]
export const DEFAULT_TTL = 15
const MAX_STEPS = 12
const MAX_CALLS_PER_STEP = 50
const str = (v, n = 20000) => String(v ?? '').slice(0, n)

export const COVERAGE = {
  free: { label: 'no approval needed', tone: 'muted', box: false },
  covered: { label: 'approved by plan', tone: 'ok', box: true },
  approved_ac: { label: 'approved by plan (changes files)', tone: 'amber', box: true },
  asks: { label: 'asks at the time', tone: 'muted', box: false },
}

// TTL answer: only a literal 5 / 15 / 60 is honoured, anything else is the default (the hub parses the same way).
export function parseTtl(v) {
  return typeof v === 'number' && TTL_OPTIONS.includes(v) ? v : DEFAULT_TTL
}

// null unless the card is a plan card the hub built; never throws on a malformed block.
export function parsePlan(c) {
  const p = c && c.kind === 'plan' && c.plan && typeof c.plan === 'object' ? c.plan : null
  if (!p || typeof p.plan_id !== 'string' || !Array.isArray(p.steps)) return null
  // Anything this parser cannot show (a call past the per-step cap, a call with a bad or repeated id, a step past the
  // cap) marks the plan truncated: the card then cannot be approved, so the count on the button is always the whole plan.
  let dropped = p.steps.length > MAX_STEPS
  const seenIds = new Set()
  const steps = p.steps.slice(0, MAX_STEPS).map((s, i) => {
    const raw = Array.isArray(s?.calls) ? s.calls : []
    if (raw.length > MAX_CALLS_PER_STEP) dropped = true
    const calls = raw.slice(0, MAX_CALLS_PER_STEP).filter((x) => {
      const ok = x && typeof x.id === 'string' && x.id.length > 0 && x.id.length <= 64 && !seenIds.has(x.id)
      if (!ok) dropped = true
      else seenIds.add(x.id)
      return ok
    }).map((x) => ({
      id: x.id,
      summary: str(x.summary, 200),
      detail: str(x.detail, 16000),
      coverage: Object.hasOwn(COVERAGE, x.coverage) ? x.coverage : 'asks', // unknown label: the strictest reading
    }))
    return { step: i + 1, tool: str(s?.tool, 60), note: str(s?.note, 120), calls } // numbered by position: a repeated or odd number cannot misnumber a row
  }).filter((s) => s.calls.length)
  if (!steps.length) return null
  const ttls = Array.isArray(p.ttl_options) ? p.ttl_options.filter((t) => TTL_OPTIONS.includes(t)) : []
  return {
    planId: p.plan_id,
    goal: str(p.goal, 200),
    taint: p.taint === 'low' ? 'low' : 'none',
    ttlOptions: ttls.length ? ttls : TTL_OPTIONS,
    defaultTtl: parseTtl(p.default_ttl),
    steps,
    truncated: dropped,
  }
}

// Everything the owner is shown, as one string. The card re-arms and clears ticks when this changes, so a request id
// re-sent with different steps, tools, arguments, order, device or lifetime is a new prompt (compare the whole string, not a hash).
export function planFingerprint(c, plan) {
  const calls = plan.steps.map((s) => `${s.step}${s.tool}${s.note}` + s.calls.map((x) => `${x.id}${x.coverage}${x.summary}${x.detail}`).join('')).join('')
  return [c?.requestId, plan.planId, plan.goal, plan.taint, plan.truncated, plan.defaultTtl, plan.ttlOptions.join(','), c?.targetDevice, calls].join('')
}

export const hasBox = (call) => COVERAGE[call.coverage]?.box === true
export const allCalls = (plan) => plan.steps.flatMap((s) => s.calls)
export const boxedCalls = (plan) => allCalls(plan).filter(hasBox)
export const amberCalls = (plan) => allCalls(plan).filter((c) => c.coverage === 'approved_ac')

// Ids left ticked (only calls that have a tick box), in card order. `off` is a Set of unticked ids.
export function tickedPlanIds(plan, off) {
  return boxedCalls(plan).filter((c) => !off.has(c.id)).map((c) => c.id)
}

export function toggled(off, id) {
  const next = new Set(off)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  return next
}

// Approve needs: something ticked, the whole card shown (not truncated), the exact-text box read, and every amber
// (changes-files) row scrolled into view at least once. `seen` is a Set of call ids.
export function canApprovePlan(plan, off, seen, cmdOk = true) {
  if (!plan || plan.truncated || !cmdOk) return false
  if (!tickedPlanIds(plan, off).length) return false
  return amberCalls(plan).every((c) => off.has(c.id) || seen.has(c.id))
}

// The button counts what is ticked. A plan with one call per step reads "Approve 2 steps" (r7 5.4); a step that holds
// several calls reads "actions", because the tick boxes are per call and the count must match what the hub will run.
export function approveLabel(plan, off) {
  const n = tickedPlanIds(plan, off).length
  if (!n) return 'Nothing ticked'
  const unit = allCalls(plan).length === plan.steps.length ? 'step' : 'action'
  return `Approve ${n} ${unit}${n === 1 ? '' : 's'}`
}

// ---- r7 presentation (pure) -------------------------------------------------------------------------------------
// Summary chips carry a SHAPE and words; colour only supports them. ring = just looks, dot = runs when approved,
// square = asks again when it gets there. Counts of "run" follow the ticks (an unticked row will not run).
export const SHAPE = { free: 'ring', covered: 'dot', approved_ac: 'dot', asks: 'square' }

export function summaryChips(plan, off = new Set()) {
  const calls = allCalls(plan)
  const looks = calls.filter((c) => c.coverage === 'free').length
  const run = calls.filter((c) => hasBox(c) && !off.has(c.id)).length
  const asks = calls.filter((c) => c.coverage === 'asks').length
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`
  return [
    looks && { shape: 'ring', n: looks, text: `${plural(looks, 'just looks', 'just look')}` },
    run && { shape: 'dot', n: run, text: `${run} run when you approve` },
    asks && { shape: 'square', n: asks, text: `${asks} ask${asks === 1 ? 's' : ''} again when ${asks === 1 ? 'it gets' : 'they get'} there` },
  ].filter(Boolean)
}

export const TTL_LABEL = { 5: '5 min', 15: '15 min', 60: '1 hour' }

// Sub-line and chip per row. Nothing here is guessed: "Snapshot first" is the hub's own claim for changes-files rows
// (the card has always said so); other rows only repeat what the coverage label says.
export function rowNotes(call) {
  if (call.coverage === 'approved_ac') return { sub: 'Snapshot first', chip: { level: 'undo', label: 'Can undo' } }
  if (call.coverage === 'covered') return { sub: 'Approved by this plan', chip: null }
  if (call.coverage === 'asks') return { sub: 'Gets its own card when it runs', chip: { level: 'ask', label: 'Asks you then' } }
  return { sub: 'Needs no approval', chip: { level: 'ask', label: 'No approval needed' } }
}

export const RUN_STATE_TEXT = { pending: 'Waiting', running: 'Running', done: 'Done', failed: 'Failed', skipped: 'Skipped', off_plan: 'Off plan' }

// The message the store sends for the three answers.
export function planAnswer(kind, { rows, ttl }) {
  if (kind === 'approve') return { approved: true, rows: Array.isArray(rows) ? rows : [], ttl_min: parseTtl(ttl) }
  if (kind === 'stepwise') return { approved: false, scope: 'stepwise' }
  return { approved: false }
}

// Deviation card header from the hub's `plan_context` block (null when the card is not off-plan).
export function planContext(c) {
  const x = c && c.planContext && typeof c.planContext === 'object' ? c.planContext : null
  if (!x) return null
  const near = x.nearest && typeof x.nearest === 'object' ? x.nearest : null
  return {
    header: x.header === 'Not in plan order' ? 'Not in plan order' : 'Not in your approved plan',
    reason: str(x.reason, 120),
    suspended: x.suspended === true,
    nearest: near ? { callId: str(near.call_id, 64), tool: str(near.tool, 60), args: near.args && typeof near.args === 'object' ? near.args : {} } : null,
  }
}

// Which top-level arg keys differ between the plan call and the requested call (for the side-by-side highlight).
export function diffKeys(a, b) {
  const keys = new Set([...Object.keys(a || {}), ...Object.keys(b || {}), ])
  return [...keys].filter((k) => JSON.stringify((a || {})[k]) !== JSON.stringify((b || {})[k])).sort()
}

// Running state: fold hub `plan_*` events into a per-call state map. States: pending | running | done | failed |
// skipped | off_plan. A plan_closed collapses the card.
export function applyPlanEvent(run, msg) {
  const r = run || { states: {}, status: 'approved', suspended: false }
  if (!msg || typeof msg.type !== 'string') return r
  if (msg.type === 'plan_step') {
    const states = { ...r.states }
    if (typeof msg.call_id === 'string' && ['running', 'done', 'failed', 'off_plan'].includes(msg.state)) states[msg.call_id] = msg.state
    return { ...r, states, suspended: r.suspended || msg.suspended === true }
  }
  if (msg.type === 'plan_decided' || msg.type === 'plan_closed') {
    return { ...r, status: str(msg.status, 20) || r.status, suspended: r.suspended || msg.status === 'suspended' }
  }
  return r
}

export const isLive = (run) => !run || ['approved', 'running'].includes(run.status)

export function closedLine(run) {
  const s = run?.status
  if (s === 'suspended') return 'Plan paused: IRIS went off-plan. Calls ask as normal.'
  if (s === 'expired') return 'Plan expired. Calls ask as normal.'
  if (s === 'cancelled') return 'Plan stopped.'
  if (s === 'declined') return 'Plan declined.'
  return 'Plan finished.'
}

export function countdown(expiresAt, now) {
  const left = Math.max(0, Math.round((expiresAt - now) / 1000))
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`
}
