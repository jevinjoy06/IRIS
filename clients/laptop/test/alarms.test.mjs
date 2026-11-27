// NF-09 client: the local alarm copy fires with the hub down, rings until dismissed, holds a power-save blocker.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { createAlarmManager, MAX_TIMER_MS, MISSED_GRACE_MS } = require('../electron/lib/alarms.js')

function harness(startMs = 1_000_000) {
  let t = startMs
  const timers = new Map()
  let nextId = 1
  const rings = []
  const blockers = { started: 0, stopped: [] }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'iris-alarms-'))
  const file = path.join(dir, 'alarms.json')
  const mk = () =>
    createAlarmManager({
      now: () => t,
      setTimer: (fn, ms) => { const id = nextId++; timers.set(id, { fn, at: t + ms, ms }); return id },
      clearTimer: (id) => timers.delete(id),
      onRing: (a) => rings.push(a),
      powerBlocker: { start: () => { blockers.started++; return 7 }, stop: (id) => blockers.stopped.push(id) },
      file,
    })
  const advance = (ms) => {
    t += ms
    for (const [id, tm] of [...timers]) if (tm.at <= t) { timers.delete(id); tm.fn() }
  }
  return { mk, advance, timers, rings, blockers, file, now: () => t }
}

test('sync schedules a local timer that rings without any hub', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'wake', fire_at: new Date(h.now() + 60_000).toISOString(), device: '' }])
  assert.equal(h.rings.length, 0)
  h.advance(60_000)
  assert.equal(h.rings.length, 1)
  assert.equal(h.rings[0].label, 'wake')
  assert.deepEqual(m.ringing().map((a) => a.id), [1])
})

test('ringing holds a power-save blocker until the alarm is dismissed', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'wake', fire_at: new Date(h.now() + 1000).toISOString() }])
  h.advance(1000)
  assert.equal(h.blockers.started, 1)
  assert.deepEqual(h.blockers.stopped, [])
  assert.equal(m.dismiss(1).ok, true)
  assert.deepEqual(h.blockers.stopped, [7])
  assert.deepEqual(m.ringing(), [])
})

test('keeps re-ringing (loop) until dismissed', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'wake', fire_at: new Date(h.now() + 1000).toISOString() }])
  h.advance(1000)
  h.advance(30_000)
  h.advance(30_000)
  assert.ok(h.rings.length >= 3)
  const before = h.rings.length
  m.dismiss(1)
  h.advance(120_000)
  assert.equal(h.rings.length, before)
})

test('snooze stops the ring and re-arms the local timer', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'wake', fire_at: new Date(h.now() + 1000).toISOString() }])
  h.advance(1000)
  const r = m.snooze(1, 9)
  assert.equal(r.ok, true)
  assert.deepEqual(m.ringing(), [])
  const n = h.rings.length
  h.advance(9 * 60_000 - 1)
  assert.equal(h.rings.length, n)
  h.advance(1)
  assert.equal(h.rings.length, n + 1)
})

test('survives a restart: alarms are reloaded from disk and a recently missed one rings', () => {
  const h = harness()
  const m = h.mk()
  m.sync([
    { id: 1, label: 'soon', fire_at: new Date(h.now() + 5000).toISOString() },
    { id: 2, label: 'ancient', fire_at: new Date(h.now() - 5 * MISSED_GRACE_MS).toISOString() },
  ])
  assert.ok(fs.existsSync(h.file))
  h.timers.clear()
  const h2 = { ...h }
  const m2 = h.mk() // "new process"
  m2.load()
  h.advance(5000)
  assert.deepEqual(h2.rings.map((a) => a.label), ['soon'])
})

test('a just-missed alarm (app was closed) rings on load; a stale one does not', () => {
  const h = harness()
  fs.writeFileSync(h.file, JSON.stringify([
    { id: 1, label: 'late', fire_at: new Date(h.now() - 60_000).toISOString() },
    { id: 2, label: 'stale', fire_at: new Date(h.now() - 2 * MISSED_GRACE_MS).toISOString() },
  ]))
  const m = h.mk()
  m.load()
  h.advance(0) // the overdue timer is armed with a 0 ms delay
  assert.deepEqual(h.rings.map((a) => a.label), ['late'])
})

test('sync replaces the set: a cancelled alarm no longer fires', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'a', fire_at: new Date(h.now() + 1000).toISOString() }])
  m.sync([])
  h.advance(5000)
  assert.equal(h.rings.length, 0)
})

test('sync does not disturb an alarm that is already ringing', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'a', fire_at: new Date(h.now() + 1000).toISOString() }])
  h.advance(1000)
  m.sync([]) // hub consumed it (one-shot) and no longer lists it
  assert.deepEqual(m.ringing().map((a) => a.id), [1])
})

test('far-future alarms re-arm in chunks under the 32-bit timer limit', () => {
  const h = harness()
  const m = h.mk()
  m.sync([{ id: 1, label: 'far', fire_at: new Date(h.now() + 40 * 86400_000).toISOString() }])
  for (const tm of h.timers.values()) assert.ok(tm.ms <= MAX_TIMER_MS)
  h.advance(MAX_TIMER_MS)
  assert.equal(h.rings.length, 0)
  assert.equal(h.timers.size, 1)
})

test('bad input is ignored, not thrown', () => {
  const h = harness()
  const m = h.mk()
  m.sync('nope')
  m.sync([null, { id: 'x' }, { id: 1, fire_at: 'not a date' }, { id: 2, label: 'ok', fire_at: new Date(h.now() + 1000).toISOString() }])
  h.advance(1000)
  assert.deepEqual(h.rings.map((a) => a.id), [2])
  assert.equal(m.dismiss(99).ok, false)
})
