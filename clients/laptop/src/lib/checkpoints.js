// U12: "What changed" and the rollback preview (r7 section 5.5). Pure helpers over the hub's /api/checkpoints shapes
// (hub/checkpoints/api.py): list rows {id,status,kind,created_at,expires_at,pinned,entries,uncovered} and the preview
// {checkpoint, rows:[{path_key,display,action,detail,default_checked}], not_covered:[phrases], limits, preview_hash}.
import { UNDO_FAILED } from './undoToast.js'
import { humanDuration } from './util.js'
// The hub decides what can be undone; this file only groups, labels and builds the request. No jargon on screen.

export const GROUPS = [
  { id: 'restore', title: 'Put back', hint: 'Files go back to how they were.' },
  { id: 'remove', title: 'Move new files to the Recycle Bin', hint: 'Files the task created. Nothing is deleted for good.' },
  { id: 'conflict', title: 'You changed these since', hint: 'Skipped unless you tick them. Ticking overwrites your edits.' },
  { id: 'cant', title: "Can't roll back", hint: '' },
]

const GROUP_OF = {
  restore: 'restore', recreate: 'restore', rename_case: 'restore', move_back: 'restore',
  remove: 'remove', conflict: 'conflict', missing_blob: 'cant', refused: 'cant',
}

/** Live checkpoints only; a snapshot taken just before a rollback belongs to that rollback's own undo. */
export const usable = (cp) => !!cp && !['expired', 'discarded', 'open'].includes(cp.status) && cp.kind !== 'pre_rollback'

/** A file path with its middle cut so the file name stays visible. Full path goes in the tooltip. */
export function middleTruncate(path, max = 56) {
  const s = String(path ?? '')
  if (s.length <= max) return s
  const cut = Math.max(s.lastIndexOf('/'), s.lastIndexOf('\\'))
  const name = cut >= 0 ? s.slice(cut + 1) : s
  if (name.length >= max - 4) return `...${name.slice(-(max - 3))}`
  const head = s.slice(0, Math.max(3, max - name.length - 4))
  return `${head}...${s.slice(cut)}`
}

/** Group preview rows by outcome. Rows the hub says need no action are dropped. Order inside a group is the hub's. */
export function groupPreview(pv) {
  const rows = Array.isArray(pv?.rows) ? pv.rows : []
  const out = { restore: [], remove: [], conflict: [], cant: [] }
  for (const r of rows) {
    const g = GROUP_OF[r.action]
    if (g) out[g].push({ ...r, group: g })
  }
  return out
}

/** Conflict rows start unticked; a row the hub cannot restore (no copy kept, outside the folder) can never be ticked. */
export const canTick = (row) => row.group !== 'cant'
export function initialTicks(pv) {
  const g = groupPreview(pv)
  return new Set([...g.restore, ...g.remove].filter((r) => r.default_checked !== false).map((r) => r.path_key))
}

export function toggleTick(ticks, row) {
  if (!canTick(row)) return ticks
  const n = new Set(ticks)
  if (n.has(row.path_key)) n.delete(row.path_key)
  else n.add(row.path_key)
  return n
}

/** Only keys still in the preview count (a stale tick never inflates the number). */
export function tickedRows(pv, ticks) {
  const g = groupPreview(pv)
  return [...g.restore, ...g.remove, ...g.conflict].filter((r) => ticks.has(r.path_key))
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`
export const rollbackLabel = (n) => (n > 0 ? `Roll back ${plural(n, 'file', 'files')}` : 'Tick something to roll back')

/** Body for POST /api/checkpoints/{id}/rollback. Ticked conflict rows go in `force`; the hash pins the preview the owner saw. */
export function rollbackRequest(pv, ticks) {
  const rows = tickedRows(pv, ticks)
  return {
    preview_hash: pv.preview_hash,
    paths: rows.map((r) => r.path_key),
    force: rows.filter((r) => r.group === 'conflict').map((r) => r.path_key),
  }
}

/** Disabled while loading, stale (the hub answered 409) or nothing is ticked. */
export const canRollBack = ({ pv, ticks, busy, stale }) => !!pv?.preview_hash && !busy && !stale && tickedRows(pv, ticks).length > 0

/** One plain line for the finished run. */
export function resultLine(res) {
  const done = (res?.restored || 0) + (res?.removed || 0) + (res?.moved_back || 0)
  const skipped = Array.isArray(res?.skipped_conflicts) ? res.skipped_conflicts.length : 0
  const failed = Array.isArray(res?.failed) ? res.failed.length : 0
  let s = done ? `Rolled back ${plural(done, 'file', 'files')}` : 'Nothing was rolled back'
  if (skipped) s += `, skipped ${plural(skipped, 'file you changed', 'files you changed')}`
  if (failed) s += `, ${plural(failed, 'file', 'files')} could not be changed`
  return `${s}.`
}

/** A 409 means the files moved on since the preview was made: reload the preview, never retry the old one. */
export function rollbackError(status, detail) {
  if (status === 409) return 'Those files changed since you looked. The list was refreshed; check it and try again.'
  if (status === 403 || status === 401) return 'This device cannot roll back files. Use a device with full access.'
  return detail && !/^HTTP/.test(detail) ? String(detail) : 'The rollback did not run. Nothing was changed.'
}

/** "Snapshots kept for 23 more hours" from the snapshot's expiry. */
export function keptText(cp, now = Date.now()) {
  if (!cp) return ''
  if (cp.pinned) return 'Snapshots kept until you remove them'
  const ms = Date.parse(cp.expires_at) - now
  if (!Number.isFinite(ms)) return ''
  if (ms <= 0) return 'Snapshot expired'
  return `Snapshots kept for ${humanDuration(ms, { more: true }) || '1 more minute'}`
}

/**
 * Which snapshot belongs to this finished task. The hub exposes no task id on /api/checkpoints rows yet (it should:
 * see docs/security/review-ui-r7-w3.md, Resolution), so a time match alone is a guess and is never enough:
 *  - a task id, when the task reports its checkpoint id or the hub rows carry `task_id`, is used exclusively;
 *  - otherwise the task must have finished, the snapshot must open inside [start, finish] (a few seconds of clock skew),
 *    the task must not be known to have changed nothing, a reported file count must equal the snapshot's, and exactly
 *    one snapshot may qualify. Anything less shows nothing.
 */
export const CLOCK_SKEW_MS = 5000
export function checkpointForTask(task, cps, skewMs = CLOCK_SKEW_MS) {
  const list = (Array.isArray(cps) ? cps : []).filter((c) => usable(c) && c.entries > 0)
  if (task?.checkpointId != null) return list.find((c) => c.id === task.checkpointId) || null
  if (list.some((c) => c.task_id != null || c.taskId != null)) {
    if (task?.id == null) return null
    const mine = list.filter((c) => (c.task_id ?? c.taskId) === task.id)
    return mine.length === 1 ? mine[0] : null
  }
  const start = Date.parse(task?.startedAt)
  const end = Date.parse(task?.finishedAt)
  if (!Number.isFinite(start) || !Number.isFinite(end)) return null
  const reported = Number.isFinite(task?.changedFiles) ? task.changedFiles : null
  if (reported === 0) return null
  const hits = list.filter((c) => {
    const at = Date.parse(c.created_at)
    return at >= start - skewMs && at <= end + skewMs && (reported === null || c.entries === reported)
  })
  return hits.length === 1 ? hits[0] : null
}

/**
 * The ticks that apply to this preview. Ticks the owner made belong to ONE preview (its hash). When the preview changed
 * (a 409 refresh) they are dropped and recomputed from the new preview, so a file that moved to "You changed these
 * since" can never stay ticked and is never sent in `force` unless the owner ticks it again.
 */
export function resolveTicks(pv, saved) {
  if (!pv?.rows) return new Set()
  if (saved && saved.hash === pv.preview_hash && saved.set instanceof Set) return saved.set
  return initialTicks(pv)
}

/** What a finished rollback run really did, from the hub's response. `remaining`: something is still not put back. */
export function rollbackOutcome(res) {
  const done = (res?.restored || 0) + (res?.removed || 0) + (res?.moved_back || 0)
  const skipped = (Array.isArray(res?.skipped_conflicts) ? res.skipped_conflicts.length : 0) + (Array.isArray(res?.failed) ? res.failed.length : 0)
  if (done > 0 && skipped === 0) return { kind: 'full', label: 'Rolled back', done, skipped, remaining: false }
  if (done === 0) return { kind: 'none', label: 'Nothing was put back', done, skipped, remaining: true }
  return { kind: 'partial', label: `${done} of ${done + skipped} put back, ${skipped} skipped`, done, skipped, remaining: true }
}

/** Result of "Undo the rollback" (an api() result) as {ok, text, note}. A run that changed nothing is not a success. */
export function undoOutcome(r) {
  if (!r || !r.ok) return { ok: false, text: UNDO_FAILED, note: '' }
  const done = (r.data?.restored || 0) + (r.data?.removed || 0) + (r.data?.moved_back || 0)
  const n = Array.isArray(r.data?.skipped_conflicts) ? r.data.skipped_conflicts.length : 0
  if (!done && !n) return { ok: false, text: UNDO_FAILED, note: '' }
  if (!n) return { ok: true, text: '', note: '' }
  const left = n === 1 ? '1 file you edited since was left as it is.' : `${n} files you edited since were left as they are.`
  return { ok: true, text: '', note: done ? left : `Nothing was put back. ${left}` }
}

/** The "What changed" row for a finished task. Null when nothing was snapshotted (the footer then stays out of the way). */
export function whatChanged(cp) {
  if (!cp || !(cp.entries > 0)) return null
  const partial = (cp.uncovered || 0) > 0
  return {
    line: `Changed ${plural(cp.entries, 'file', 'files')}`,
    chip: { label: partial ? 'Some of it can be undone' : 'Can undo', tone: partial ? 'warn' : 'ok' },
    note: partial ? `${plural(cp.uncovered, 'change', 'changes')} can't be rolled back.` : '',
    canRollBack: usable(cp),
  }
}
