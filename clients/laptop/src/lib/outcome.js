// Task outcomes. The hub decides the outcome from facts (see hub/agent/runner.py
// classify_outcome); the UI only renders it, with one calm treatment each.
//   done      goal achieved                       green check
//   partial   some of it worked                   amber
//   declined  you refused a confirmation          neutral, not an error
//   failed    could not do it / model error       red cross + reason
//   cancelled interrupted or disconnected         grey
//   timed_out ran out of time                     grey

export const OUTCOMES = ['done', 'partial', 'declined', 'failed', 'cancelled', 'timed_out']

export const OUTCOME_META = {
  running: { label: 'Running', tone: 'warn', mark: 'running', text: 'text-tx-3' },
  done: { label: 'Done', tone: 'ok', mark: 'ok', text: 'text-st-ok' },
  partial: { label: 'Partly done', tone: 'warn', mark: 'partial', text: 'text-st-acting' },
  declined: { label: 'You declined', tone: 'plain', mark: 'declined', text: 'text-tx-2' },
  failed: { label: 'Failed', tone: 'fail', mark: 'fail', text: 'text-st-fail' },
  cancelled: { label: 'Cancelled', tone: 'plain', mark: 'muted', text: 'text-tx-3' },
  timed_out: { label: 'Timed out', tone: 'plain', mark: 'muted', text: 'text-tx-3' },
}

export function outcomeMeta(status) {
  return OUTCOME_META[status] || OUTCOME_META.done
}

// Outcome of a finished activity event. Older hubs only sent kind + ok, so fall
// back to the legacy meaning, but never read a failed event as a success.
export function outcomeOfEvent(ev) {
  const o = ev?.outcome || ev?.data?.outcome
  if (OUTCOMES.includes(o)) return o
  if (ev?.kind === 'task_finished') return ev.ok === false ? 'failed' : 'done'
  if (ev?.data?.cancelled) return 'cancelled'
  if (ev?.data?.reason === 'time') return 'timed_out'
  return 'failed'
}

// Outcome of a REST /api/tasks row (outcome field, else the legacy status word).
export function outcomeOfRest(raw) {
  if (OUTCOMES.includes(raw?.outcome)) return raw.outcome
  const s = String(raw?.status || raw?.state || 'done').toLowerCase()
  if (s.startsWith('run')) return 'running'
  if (OUTCOMES.includes(s)) return s
  if (s.startsWith('fail') || s === 'error') return 'failed'
  return 'done'
}

// A step the user (or a timeout) refused is not a malfunction.
export function isDeclinedText(text) {
  return /user declined|you declined|confirmation timed out|declined/i.test(String(text || ''))
}

export function stepStatusOf(ev) {
  if (ev.ok === false) return ev.data?.declined || isDeclinedText(ev.detail || ev.title) ? 'declined' : 'fail'
  return 'ok'
}

// What a step still marked "running" becomes when its task ends.
export function settleStep(stepStatus, outcome) {
  if (stepStatus !== 'running') return stepStatus
  if (outcome === 'failed') return 'fail'
  if (outcome === 'cancelled' || outcome === 'timed_out') return 'muted'
  return 'ok'
}

// Task list filter chips: one group per question a person asks ("what failed?", "what is running?").
export const OUTCOME_GROUPS = [
  { id: 'all', label: 'All', match: () => true },
  { id: 'running', label: 'Running', match: (s) => s === 'running' },
  { id: 'done', label: 'Done', match: (s) => s === 'done' || s === 'partial' },
  { id: 'failed', label: 'Failed', match: (s) => s === 'failed' || s === 'timed_out' },
  { id: 'stopped', label: 'Stopped', match: (s) => s === 'declined' || s === 'cancelled' },
]

export function filterTasks(list, { q = '', group = 'all' } = {}) {
  const g = OUTCOME_GROUPS.find((x) => x.id === group) || OUTCOME_GROUPS[0]
  const needle = String(q).trim().toLowerCase()
  return (list || []).filter((t) => g.match(t.status) && (!needle || `${t.title} ${t.summary || ''} ${t.reason || ''}`.toLowerCase().includes(needle)))
}
