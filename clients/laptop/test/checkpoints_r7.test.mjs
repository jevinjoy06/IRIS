// U12: What changed, rollback preview and undo toast (pure parts).
import test from 'node:test'
import assert from 'node:assert/strict'
import * as ck from '../src/lib/checkpoints.js'
import * as ut from '../src/lib/undoToast.js'

const pv = {
  preview_hash: 'a'.repeat(64),
  checkpoint: { id: 'c1', expires_at: new Date(Date.now() + 5 * 3600000).toISOString() },
  rows: [
    { path_key: 'k1', display: 'C:/Users/me/Downloads/a.txt', action: 'restore', detail: '', default_checked: true },
    { path_key: 'k2', display: 'C:/Users/me/Downloads/b.txt', action: 'remove', detail: '', default_checked: true },
    { path_key: 'k3', display: 'C:/Users/me/Downloads/c.txt', action: 'conflict', detail: 'changed since the task', default_checked: false },
    { path_key: 'k4', display: 'C:/Users/me/Downloads/d.txt', action: 'missing_blob', detail: 'no copy was kept', default_checked: false },
    { path_key: 'k5', display: 'C:/Users/me/Downloads/e.txt', action: 'nothing', detail: '', default_checked: false },
    { path_key: 'k6', display: 'C:/Users/me/Downloads/f.txt', action: 'move_back', detail: '', default_checked: true },
  ],
}

test('rows group by outcome; rows needing no action are dropped', () => {
  const g = ck.groupPreview(pv)
  assert.deepEqual(g.restore.map((r) => r.path_key), ['k1', 'k6'])
  assert.deepEqual(g.remove.map((r) => r.path_key), ['k2'])
  assert.deepEqual(g.conflict.map((r) => r.path_key), ['k3'])
  assert.deepEqual(g.cant.map((r) => r.path_key), ['k4'])
})

test('conflict rows start unticked; rows that cannot be restored can never be ticked', () => {
  const t = ck.initialTicks(pv)
  assert.deepEqual([...t].sort(), ['k1', 'k2', 'k6'])
  const g = ck.groupPreview(pv)
  assert.equal(ck.toggleTick(t, g.cant[0]).has('k4'), false)
  assert.equal(ck.toggleTick(t, g.conflict[0]).has('k3'), true)
})

test('button count matches the ticks and the label pluralises', () => {
  let t = ck.initialTicks(pv)
  assert.equal(ck.tickedRows(pv, t).length, 3)
  assert.equal(ck.rollbackLabel(3), 'Roll back 3 files')
  assert.equal(ck.rollbackLabel(1), 'Roll back 1 file')
  assert.equal(ck.rollbackLabel(0), 'Tick something to roll back')
  t = ck.toggleTick(t, ck.groupPreview(pv).conflict[0])
  assert.equal(ck.tickedRows(pv, t).length, 4)
  assert.equal(ck.tickedRows(pv, new Set([...t, 'gone'])).length, 4, 'a stale tick never counts')
})

test('request carries the preview hash and sends ticked conflicts as force', () => {
  const t = ck.toggleTick(ck.initialTicks(pv), ck.groupPreview(pv).conflict[0])
  const body = ck.rollbackRequest(pv, t)
  assert.equal(body.preview_hash, pv.preview_hash)
  assert.deepEqual(body.force, ['k3'])
  assert.ok(body.paths.includes('k3') && body.paths.includes('k1'))
  assert.deepEqual(ck.rollbackRequest(pv, ck.initialTicks(pv)).force, [])
})

test('rollback is disabled while loading, busy, or with nothing ticked', () => {
  const t = ck.initialTicks(pv)
  assert.equal(ck.canRollBack({ pv: null, ticks: t }), false)
  assert.equal(ck.canRollBack({ pv, ticks: t, busy: true }), false)
  assert.equal(ck.canRollBack({ pv, ticks: new Set() }), false)
  assert.equal(ck.canRollBack({ pv, ticks: t }), true)
})

test('result and error copy is plain; a 409 asks the owner to look again', () => {
  assert.equal(ck.resultLine({ restored: 4, removed: 2, skipped_conflicts: [], failed: [] }), 'Rolled back 6 files.')
  assert.match(ck.resultLine({ restored: 1, skipped_conflicts: ['x'] }), /Rolled back 1 file, skipped 1 file you changed/)
  assert.equal(ck.resultLine({}), 'Nothing was rolled back.')
  assert.match(ck.rollbackError(409), /changed since you looked/)
  assert.match(ck.rollbackError(403), /cannot roll back/)
})

test('long paths keep the file name visible', () => {
  const name = 'quarterly-report-final-v7.docx'
  const p = `C:/Users/someone/Documents/${'deep/'.repeat(30)}${name}`
  const m = ck.middleTruncate(p, 56)
  assert.ok(m.length <= 56 && m.endsWith(name) && m.includes('...'))
  const unbroken = 'x'.repeat(40) + '.txt'
  assert.ok(ck.middleTruncate('C:/d/' + unbroken.repeat(3), 30).length <= 30)
  assert.equal(ck.middleTruncate('a/b.txt'), 'a/b.txt')
})

test('kept text counts down from the expiry, pinned never expires', () => {
  const now = Date.parse('2026-01-01T00:00:00Z')
  assert.equal(ck.keptText({ expires_at: '2026-01-02T00:00:00Z' }, now), 'Snapshots kept for 24 more hours')
  assert.match(ck.keptText({ expires_at: '2026-01-01T00:30:00Z' }, now), /30 more minutes/)
  assert.equal(ck.keptText({ expires_at: '2025-12-31T00:00:00Z' }, now), 'Snapshot expired')
  assert.match(ck.keptText({ pinned: 1, expires_at: '2025-12-31T00:00:00Z' }, now), /until you remove/)
})

const pick = (o) => ({ kind: o.kind, label: o.label, remaining: o.remaining })
const T = { startedAt: '2026-01-01T10:00:00Z', finishedAt: '2026-01-01T10:05:00Z' }
const cpx = (id, at, o = {}) => ({ id, created_at: at, status: 'closed', kind: 'task', entries: 3, uncovered: 0, ...o })

test('a task matches its snapshot only when the snapshot opened inside the run', () => {
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T10:02:00Z'), cpx('b', '2026-01-01T12:00:00Z')])?.id, 'a')
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T10:02:00Z'), cpx('b', '2026-01-01T10:03:00Z')]), null)
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T10:02:00Z', { status: 'expired' })]), null)
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T10:02:00Z', { kind: 'pre_rollback' })]), null)
  assert.equal(ck.checkpointForTask({}, [cpx('a', '2026-01-01T10:02:00Z')]), null)
})

test('the old 120 s slack is gone: a snapshot just outside the run is not this task\'s', () => {
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T10:06:00Z')]), null)
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T09:59:00Z')]), null)
  assert.equal(ck.checkpointForTask(T, [cpx('a', '2026-01-01T10:05:03Z')])?.id, 'a') // small clock skew is fine
})

test('a task with no finish time shows nothing', () => {
  assert.equal(ck.checkpointForTask({ startedAt: T.startedAt }, [cpx('a', '2026-01-01T10:02:00Z')]), null)
  assert.equal(ck.checkpointForTask({ startedAt: T.startedAt, finishedAt: null }, [cpx('a', '2026-01-01T10:30:00Z')]), null)
})

test('a task that changed no files is never offered another task\'s snapshot (the review scenario)', () => {
  const quiet = { id: 't1', startedAt: '2026-01-01T10:00:00Z', finishedAt: '2026-01-01T10:01:00Z', changedFiles: 0 }
  assert.equal(ck.checkpointForTask(quiet, [cpx('other', '2026-01-01T10:00:30Z', { entries: 4 })]), null) // concurrent busy task
  const quiet2 = { id: 't2', startedAt: '2026-01-01T10:02:00Z', finishedAt: '2026-01-01T10:03:00Z' }
  assert.equal(ck.checkpointForTask(quiet2, [cpx('x', '2026-01-01T10:00:30Z')]), null) // the next task, snapshot from before it started
})

test('a reported file count must agree with the snapshot', () => {
  assert.equal(ck.checkpointForTask({ ...T, changedFiles: 3 }, [cpx('a', '2026-01-01T10:02:00Z')])?.id, 'a')
  assert.equal(ck.checkpointForTask({ ...T, changedFiles: 2 }, [cpx('a', '2026-01-01T10:02:00Z')]), null)
  assert.equal(ck.checkpointForTask({ ...T, changedFiles: 4 }, [cpx('a', '2026-01-01T10:02:00Z', { uncovered: 1, entries: 4 })])?.id, 'a')
})

test('a task id on the hub rows is used exclusively', () => {
  const t = { ...T, id: 'task-1' }
  assert.equal(ck.checkpointForTask(t, [cpx('a', '2026-01-01T10:02:00Z', { task_id: 'task-1' }), cpx('b', '2026-01-01T10:02:10Z', { task_id: 'task-2' })])?.id, 'a')
  assert.equal(ck.checkpointForTask(t, [cpx('b', '2026-01-01T10:02:10Z', { task_id: 'task-2' })]), null)
  assert.equal(ck.checkpointForTask({ ...T, id: 'task-1', checkpointId: 'a' }, [cpx('a', '2026-01-01T09:00:00Z')])?.id, 'a')
})

test('after a 409 the ticks are recomputed from the NEW preview (report.docx scenario)', () => {
  const row = (k, action, dc) => ({ path_key: k, display: `C:/Docs/${k}`, action, detail: '', default_checked: dc })
  const old = { preview_hash: 'h1', rows: [row('report.docx', 'restore', true), row('b.txt', 'restore', true)] }
  const saved = { hash: 'h1', set: ck.initialTicks(old) }
  assert.ok(ck.resolveTicks(old, saved).has('report.docx'))
  const fresh = { preview_hash: 'h2', rows: [row('report.docx', 'conflict', false), row('b.txt', 'restore', true)] }
  const t = ck.resolveTicks(fresh, saved)
  assert.equal(t.has('report.docx'), false)
  assert.deepEqual([...t], ['b.txt'])
  const req = ck.rollbackRequest(fresh, t)
  assert.deepEqual(req.force, [])
  assert.deepEqual(req.paths, ['b.txt'])
  assert.equal(req.preview_hash, 'h2')
  assert.equal(ck.canRollBack({ pv: old, ticks: saved.set, busy: false, stale: true }), false)
  const mine = { hash: 'h2', set: ck.toggleTick(t, ck.groupPreview(fresh).conflict[0]) }
  assert.deepEqual(ck.rollbackRequest(fresh, ck.resolveTicks(fresh, mine)).force, ['report.docx'])
  assert.equal(ck.resolveTicks(null, saved).size, 0)
})

test('rollback outcome tells what was really put back', () => {
  assert.deepEqual(pick(ck.rollbackOutcome({ restored: 3 })), { kind: 'full', label: 'Rolled back', remaining: false })
  assert.deepEqual(pick(ck.rollbackOutcome({ restored: 0, removed: 0, skipped_conflicts: ['a'] })), { kind: 'none', label: 'Nothing was put back', remaining: true })
  assert.deepEqual(pick(ck.rollbackOutcome({})), { kind: 'none', label: 'Nothing was put back', remaining: true })
  const part = ck.rollbackOutcome({ restored: 2, skipped_conflicts: ['a', 'b'], failed: ['c: x'] })
  assert.equal(part.kind, 'partial')
  assert.equal(part.label, '2 of 5 put back, 3 skipped')
  assert.equal(part.remaining, true)
  assert.equal(ck.rollbackOutcome({ restored: 1, moved_back: 1, removed: 1 }).kind, 'full')
})

test('undo outcome: failure is plain, skipped files are named', () => {
  assert.equal(ck.undoOutcome({ ok: false, status: 409 }).ok, false)
  assert.equal(ck.undoOutcome({ ok: false }).text, 'Could not undo that. Nothing was changed.')
  assert.equal(ck.undoOutcome({ ok: true, data: { restored: 2 } }).note, '')
  assert.match(ck.undoOutcome({ ok: true, data: { restored: 2, skipped_conflicts: ['a'] } }).note, /1 file you edited since was left as it is/)
  assert.match(ck.undoOutcome({ ok: true, data: { restored: 0, skipped_conflicts: ['a', 'b'] } }).note, /2 files you edited since were left as they are/)
  assert.equal(ck.undoOutcome({ ok: true, data: { restored: 0, removed: 0 } }).ok, false)
})

test('settleUndo: failure keeps the toast open with a plain error; a note is shown; success closes', () => {
  assert.deepEqual(ut.settleUndo({ ok: false, text: 'Could not undo that. Nothing was changed.' }), { dismiss: false, text: 'Could not undo that. Nothing was changed.', error: true })
  assert.equal(ut.settleUndo(undefined).dismiss, true)
  assert.equal(ut.settleUndo({ ok: true, note: '' }).dismiss, true)
  const n = ut.settleUndo({ ok: true, note: '1 file you edited since was left as it is.' })
  assert.equal(n.dismiss, false)
  assert.equal(n.error, false)
  assert.match(n.text, /left as it is/)
  assert.equal(ut.settleUndo(new Error('x')).dismiss, false)
})

test('what changed: absent without entries; partial coverage says so', () => {
  assert.equal(ck.whatChanged(null), null)
  assert.equal(ck.whatChanged({ entries: 0, status: 'closed' }), null)
  const full = ck.whatChanged({ entries: 1, uncovered: 0, status: 'closed' })
  assert.equal(full.line, 'Changed 1 file')
  assert.equal(full.chip.label, 'Can undo')
  const part = ck.whatChanged({ entries: 5, uncovered: 2, status: 'closed' })
  assert.equal(part.chip.tone, 'warn')
  assert.match(part.note, /2 changes can't be rolled back/)
  assert.equal(ck.whatChanged({ entries: 2, status: 'expired' }).canRollBack, false)
})

test('undo toast: countdown stops when paused (hover, focus, hidden window)', () => {
  assert.equal(ut.tick(10000, 1000, false), 9000)
  assert.equal(ut.tick(10000, 1000, true), 10000)
  assert.equal(ut.tick(500, 1000, false), 0)
  assert.equal(ut.isPaused({ hover: false, focus: false, hidden: true }), true)
  assert.equal(ut.isPaused({ hover: true }), true)
  assert.equal(ut.isPaused({}), false)
  assert.equal(ut.secondsLeft(9100), 10)
  assert.equal(ut.UNDO_MS, 10000)
})

test('undo toast: the newest replaces the older one and a stale dismiss does nothing', () => {
  const seen = []
  const off = ut.subscribeToast((t) => seen.push(t?.text ?? null))
  const a = ut.showUndo({ text: 'one' })
  const b = ut.showUndo({ text: 'two' })
  ut.dismissToast(a)
  assert.equal(seen.at(-1), 'two')
  ut.dismissToast(b)
  assert.equal(seen.at(-1), null)
  off()
})

test('memory toast copy: content only when saved and not sensitive; held writes show nothing', () => {
  assert.equal(ut.memoryToastText({ preview: 'prefers Celsius' }), 'Saved: prefers Celsius')
  assert.equal(ut.memoryToastText({ preview: 'x', sensitive: true }), 'Saved to memory')
  assert.equal(ut.memoryToastText({ preview: 'secret', held: true }), 'Held for review')
})

test('durations are humanized: hours, then days, then weeks (b10 finding 7)', async () => {
  const { humanDuration } = await import('../src/lib/util.js')
  const H = 3600000
  assert.equal(humanDuration(23 * H, { more: true }), '23 more hours')
  assert.equal(humanDuration(167 * H, { more: true }), '6 more days')
  assert.equal(humanDuration(7 * 24 * H), '7 days')
  assert.equal(humanDuration(20 * 24 * H), '2 weeks')
  assert.equal(humanDuration(90 * 1000), '2 minutes')
  assert.equal(humanDuration(0), '')
  assert.equal(humanDuration(NaN), '')
  assert.equal(ck.keptText({ expires_at: '2026-01-08T00:00:00Z' }, Date.parse('2026-01-01T01:00:00Z')), 'Snapshots kept for 6 more days')
})

test('a rollback undo lasts 15 s; the memory toast stays 10 s; the sheet passes it on and the toast clears the side sheet', async () => {
  const fs = await import('node:fs')
  assert.equal(ut.ROLLBACK_UNDO_MS, 15000)
  assert.equal(ut.UNDO_MS, 10000)
  assert.equal(ut.tick(15000, 1000, true), 15000, 'still paused on hover, focus or hidden')
  assert.match(fs.readFileSync(new URL('../src/components/RollbackSheet.jsx', import.meta.url), 'utf8'), /ms: ROLLBACK_UNDO_MS/)
  assert.match(fs.readFileSync(new URL('../src/components/UndoToast.jsx', import.meta.url), 'utf8'), /md:right-\[calc\(440px\+1rem\)\]/)
})

test('after Done on a finished rollback focus goes to the footer, not the page top', async () => {
  const fs = await import('node:fs')
  const src = fs.readFileSync(new URL('../src/components/Steps.jsx', import.meta.url), 'utf8')
  assert.match(src, /btnRef\.current \|\| secRef\.current/)
  assert.match(src, /onClose=\{closeSheet\}/)
})
