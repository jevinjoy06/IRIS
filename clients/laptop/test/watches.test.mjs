import test from 'node:test'
import assert from 'node:assert/strict'
import { watchStatus, ago, watchView, canEnable, changeCounts, newWatchBody } from '../src/lib/watches.js'

test('status pills and tolerance of junk', () => {
  assert.deepEqual(watchStatus('proposed'), { label: 'Proposed', tone: 'warn' })
  assert.equal(watchStatus('weird').label, 'weird')
  assert.equal(watchStatus(undefined).label, 'Unknown')
})

test('ago formats and tolerates bad input', () => {
  const now = Date.parse('2026-11-20T12:00:00Z')
  assert.equal(ago('2026-11-20T11:48:00Z', now), '12 min ago')
  assert.equal(ago('2026-11-20T09:00:00Z', now), '3 h ago')
  assert.equal(ago('nope', now), 'never')
  assert.equal(ago('2026-11-20T12:05:00Z', now), 'just now')
})

test('watchView strips control/bidi characters from third-party-derived text', () => {
  const v = watchView({ id: 'w_1', label: 'a‮b\u0000c', status: 'error', kind: 'web', target_display: 'ex.com/x', last_error: 'boom' })
  assert.equal(v.label, 'abc')
  assert.equal(v.canPause, true)
  assert.equal(v.canResume, true)
  assert.equal(v.proposed, false)
})

test('a proposed watch is enabled only by the exact typed label', () => {
  const w = { status: 'proposed', label: 'Course page' }
  assert.equal(canEnable(w, 'Course page'), true)
  assert.equal(canEnable(w, 'course page'), false)
  assert.equal(canEnable({ status: 'active', label: 'x' }, 'x'), false)
})

test('counts and new-watch body', () => {
  assert.equal(changeCounts({ added: 4, removed: 1 }), '4 added, 1 removed')
  assert.equal(changeCounts({ added: 0, removed: 0 }), 'changed')
  assert.deepEqual(newWatchBody({ kind: 'web', target: ' https://a.b/ ', label: '', every: '1h' }), { kind: 'web', target: 'https://a.b/', every: '1h' })
})
