// U13: Scheduled place: aggregate list, per-module fallback, pause/resume delegation, tabs.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { EMPTY, WATCH_NOTE, fromAggregate, fromModules, nextText, pauseAction, sortRows, whenLine } from '../src/lib/scheduled.js'
import { PLACES, groups, placeOf, normalizeView } from '../src/lib/nav.js'

const NOW = Date.parse('2026-01-01T10:00:00Z')

test('Scheduled has Upcoming, Routines, Skills, Watches and Automations tabs; old ids still land there', () => {
  const p = PLACES.find((x) => x.id === 'scheduled')
  assert.deepEqual(p.tabs.map((t) => t.label), ['Upcoming', 'Routines', 'Skills', 'Watches', 'Automations'])
  for (const v of ['scheduled', 'scenes', 'skills', 'watches', 'automations']) assert.equal(placeOf(v).place.id, 'scheduled', v)
  assert.equal(normalizeView('watches'), 'watches')
  assert.equal(groups({ labs: false }).more.find((x) => x.id === 'scheduled').tabs.some((t) => t.view === 'scenes'), false, 'Labs off hides Routines only')
})

test('every tab view has a component in the Command Center', () => {
  const src = fs.readFileSync(new URL('../src/components/CommandCenter.jsx', import.meta.url), 'utf8')
  const p = PLACES.find((x) => x.id === 'scheduled')
  for (const t of p.tabs) assert.match(src, new RegExp(`\\b${t.view}: `), t.view)
})

test('aggregate rows are used as given; unknown kinds survive', () => {
  const rows = fromAggregate({ items: [{ kind: 'alarm', id: 7, title: 'Wake up', next_run: '2026-01-01T11:00:00Z', paused: false }, { kind: 'future-kind', id: 'x', title: 'T' }] })
  assert.equal(rows.length, 2)
  assert.equal(rows[0].via, 'aggregate')
  assert.equal(rows[1].kind, 'future-kind')
  assert.deepEqual(fromAggregate(null), [])
  assert.equal(fromAggregate([{ id: 1 }])[0].title, 'Untitled')
})

test('module fallback merges schedules, watches and automations; deleted rules are skipped', () => {
  const rows = fromModules({
    schedules: [{ id: 1, goal: 'Check the weather', next_run: '2026-01-01T11:00:00Z', interval_s: 86400, enabled: 1 }],
    watches: { watches: [{ id: 'w1', label: 'Tuition page', status: 'active', last_change_at: '2026-01-01T09:00:00Z' }, { id: 'w2', label: 'Draft', status: 'proposed' }] },
    automations: { rules: [{ id: 'r1', name: 'Morning', status: 'enabled' }, { id: 'r2', name: 'Gone', status: 'deleted' }, { id: 'r3', name: 'Off', status: 'disabled' }] },
  })
  assert.deepEqual(rows.map((r) => `${r.kind}:${r.id}`), ['schedule:1', 'watch:w1', 'watch:w2', 'automation:r1', 'automation:r3'])
  assert.equal(rows.find((r) => r.id === 'w2').proposed, true)
  assert.equal(rows.find((r) => r.id === 'r3').paused, true)
})

test('order: drafts first, then soonest, then untimed, paused last', () => {
  const rows = sortRows(fromModules({
    schedules: [{ id: 1, goal: 'Late', next_run: '2026-01-02T00:00:00Z', enabled: 1 }, { id: 2, goal: 'Soon', next_run: '2026-01-01T10:30:00Z', enabled: 1 }, { id: 3, goal: 'Stopped', next_run: '2026-01-01T10:10:00Z', enabled: 0 }],
    watches: [{ id: 'w', label: 'A watch', status: 'active' }, { id: 'p', label: 'Draft', status: 'proposed' }],
  }))
  assert.deepEqual(rows.map((r) => r.title), ['Draft', 'Soon', 'Late', 'A watch', 'Stopped'])
})

test('copy: plain whenLine and the empty state teaches by example', () => {
  assert.equal(nextText('2026-01-01T10:05:00Z', NOW), 'in 5 min')
  assert.equal(nextText('nope', NOW), '')
  assert.equal(whenLine({ paused: true }), 'Paused')
  assert.equal(whenLine({ proposed: true }), 'Waiting for you to turn it on')
  assert.equal(whenLine({ next: '2026-01-01T11:00:00Z', every: 'every day' }, NOW), 'next in 1 h, every day')
  assert.match(EMPTY.body, /Ask IRIS/)
})

test('pause and resume delegate to the aggregate; the fallback only offers what the owning module allows', () => {
  const agg = { kind: 'watch', id: 'a b', via: 'aggregate', paused: false }
  assert.deepEqual(pauseAction(agg), { verb: 'Pause', path: '/api/scheduled/watch/a%20b/pause', method: 'POST', body: {} })
  assert.equal(pauseAction({ ...agg, paused: true }).path, '/api/scheduled/watch/a%20b/resume')
  const w = { kind: 'watch', id: 'w1', via: 'module', paused: false }
  assert.deepEqual(pauseAction(w), { verb: 'Pause', path: '/api/watches/w1', method: 'PATCH', body: { status: 'paused' } })
  assert.equal(pauseAction({ ...w, paused: true }).body.status, 'active')
  assert.equal(pauseAction({ kind: 'automation', id: 'r', via: 'module', paused: false }).path, '/api/automations/r/disable')
  assert.equal(pauseAction({ kind: 'automation', id: 'r', via: 'module', paused: true }), null, 'switching a rule on is typed, in its own tab')
  assert.equal(pauseAction({ kind: 'schedule', id: '1', via: 'module', paused: false }), null)
  assert.equal(pauseAction({ ...w, proposed: true }), null)
})

test('a watch notice is never read aloud (copy says so)', () => {
  assert.match(WATCH_NOTE, /never reads the notice out loud/)
})

test('worst case: 300 rows, unbroken titles and emoji do not throw', () => {
  const rows = Array.from({ length: 300 }, (_, i) => ({ id: i, goal: 'x'.repeat(500) + '😀', next_run: i % 3 ? null : 'bad', enabled: i % 2 }))
  const out = sortRows(fromModules({ schedules: rows }))
  assert.equal(out.length, 300)
  assert.ok(out.every((r) => r.title.length <= 123))
})

test('a one-off schedule is not labelled "Repeats" (b10 QA)', async () => {
  const { kindLabel } = await import('../src/lib/scheduled.js')
  const rows = fromModules({ schedules: [{ id: 1, goal: 'Once', next_run: '2026-01-01T11:00:00Z', interval_s: null }, { id: 2, goal: 'Daily', next_run: '2026-01-01T11:00:00Z', interval_s: 86400 }] })
  assert.equal(kindLabel(rows[0]), 'One time')
  assert.equal(kindLabel(rows[1]), 'Repeats')
  assert.equal(kindLabel({ kind: 'schedule', via: 'aggregate' }), 'Repeats')
  assert.equal(kindLabel({ kind: 'watch' }), 'Watch')
  assert.equal(kindLabel({ kind: 'future-kind' }), 'future-kind')
})

test('the aggregate carries can_pause / can_resume and the interval: a one-off has no button and says One time', async () => {
  const { kindLabel } = await import('../src/lib/scheduled.js')
  const rows = fromAggregate({ items: [
    { kind: 'schedule', id: '1', title: 'daily', type: 'repeating', interval_s: 86400, next_run: null, paused: true, can_pause: false, can_resume: true },
    { kind: 'schedule', id: '2', title: 'once', type: 'one_off', interval_s: null, paused: false, can_pause: false, can_resume: false },
    { kind: 'schedule', id: '3', title: 'old hub row' },
  ] })
  assert.equal(pauseAction(rows[0]).path, '/api/scheduled/schedule/1/resume')
  assert.equal(kindLabel(rows[0]), 'Repeats')
  assert.equal(whenLine(rows[0]), 'Paused')
  assert.equal(pauseAction(rows[1]), null)
  assert.equal(kindLabel(rows[1]), 'One time')
  assert.equal(pauseAction(rows[2]).verb, 'Pause', 'a hub that sends no flags keeps the old behaviour')
})

// ---- b10: protected schedules (hub contract: tests/test_scheduled_aggregate.py::test_protected_schedule_rules) ------
import { PROTECTED_CONFIRM, protectionPausedAny } from '../src/lib/scheduled.js'

const prot = (extra = {}) => fromAggregate({ items: [{ kind: 'schedule', id: 5, title: 'nightly backup', type: 'repeating', protected: true, can_pause: true, can_resume: false, paused: false, ...extra }] })[0]

test('protected rows carry the hub flags; the Pause needs an explicit confirm that sends {confirm:true}', () => {
  const r = prot()
  assert.equal(r.protected, true)
  const a = pauseAction(r)
  assert.equal(a.verb, 'Pause')
  assert.deepEqual(a.body, {}, 'the plain body never carries confirm')
  assert.deepEqual(a.confirmBody, { confirm: true })
  assert.equal(a.confirm, PROTECTED_CONFIRM)
  assert.equal(a.path, '/api/scheduled/schedule/5/pause')
  assert.equal(pauseAction({ ...r, protected: false }).confirm, undefined, 'unprotected rows pause without a dialog')
})

test('a protected row the caller may not pause (admin client) shows no Pause', () => {
  assert.equal(pauseAction(prot({ can_pause: false })), null)
})

test('protection paused: state line, Resume without a dialog, top level flag', () => {
  const r = prot({ paused: true, protection_paused: true, can_pause: false, can_resume: true })
  assert.equal(r.protectionPaused, true)
  assert.equal(whenLine(r), 'Protection paused')
  const a = pauseAction(r)
  assert.equal(a.verb, 'Resume')
  assert.equal(a.confirm, undefined)
  assert.equal(a.path, '/api/scheduled/schedule/5/resume')
  assert.equal(protectionPausedAny({ protection_paused: true, items: [] }), true)
  assert.equal(protectionPausedAny({ protection_paused: false, items: [{ protection_paused: true }] }), true)
  assert.equal(protectionPausedAny({ protection_paused: false, items: [{}] }), false)
  assert.equal(protectionPausedAny(null), false)
})

test('ScheduledView never posts before the confirm and shows the Protected badge', () => {
  const src = fs.readFileSync(new URL('../src/views/ScheduledView.jsx', import.meta.url), 'utf8')
  assert.match(src, /if \(a\.confirm && !confirmed\)/)
  assert.match(src, /Protected/)
  assert.match(src, /role="alertdialog"/)
})

test('the Routines tab opens a page titled Routines', () => {
  const src = fs.readFileSync(new URL('../src/views/ScenesView.jsx', import.meta.url), 'utf8')
  assert.doesNotMatch(src, /title="Scenes"/)
  assert.match(src, /<ViewHeader title="Routines"/)
})
