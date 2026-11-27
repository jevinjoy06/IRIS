import test from 'node:test'
import assert from 'node:assert/strict'
import { buildChecklist, pendingCount } from '../src/lib/onboarding.js'

const dev = (n) => Array.from({ length: n }, (_, i) => ({ device_id: `d${i}`, can_execute: true }))
const doctor = (over = {}) => ({
  checks: [
    { name: 'Voice libraries', status: 'PASS', detail: 'ok' },
    { name: 'Voice models', status: over.voice || 'PASS', detail: 'Kokoro model missing', hint: 'Run: python scripts/fetch_voice_models.py' },
    { name: 'Google', status: over.google || 'PASS', detail: over.googleDetail || 'connected (read-only calendar and email)', hint: 'Run: python scripts/google_auth.py' },
  ],
})
const byId = (l, id) => l.find((i) => i.id === id)

test('everything ready: only "try it" left', () => {
  const l = buildChecklist({ doctor: doctor(), google: { authorized: true }, devices: dev(2), connected: true })
  assert.deepEqual(l.map((i) => i.done), [true, true, true, false])
  assert.equal(pendingCount(l), 1)
})

test('voice warns surface the doctor detail and hint', () => {
  const v = byId(buildChecklist({ doctor: doctor({ voice: 'WARN' }), google: null, devices: [], connected: true }), 'voice')
  assert.equal(v.done, false)
  assert.match(v.body, /Kokoro model missing/)
  assert.match(v.hint, /fetch_voice_models/)
})

test('google follows /api/google/status first, doctor second', () => {
  assert.equal(byId(buildChecklist({ doctor: doctor(), google: { authorized: false }, devices: [], connected: true }), 'google').done, false)
  assert.equal(byId(buildChecklist({ doctor: doctor({ google: 'INFO', googleDetail: 'not set up (optional: calendar and email)' }), google: null, devices: [], connected: true }), 'google').done, false)
  assert.equal(byId(buildChecklist({ doctor: doctor(), google: null, devices: [], connected: true }), 'google').done, true)
})

test('no doctor data: nothing is claimed done, nothing throws', () => {
  const l = buildChecklist({ doctor: null, google: null, devices: null, connected: false })
  assert.equal(byId(l, 'voice').done, false)
  assert.equal(byId(l, 'laptop').done, false)
  assert.equal(byId(l, 'try').action.disabled, true)
  assert.equal(pendingCount(l), 4)
})

test('a second executing device completes "connect another device"', () => {
  assert.equal(byId(buildChecklist({ doctor: null, google: null, devices: dev(1), connected: true }), 'laptop').done, false)
  assert.equal(byId(buildChecklist({ doctor: null, google: null, devices: dev(2), connected: true }), 'laptop').done, true)
})

test('voice step names the real wake phrase, not "computer"', () => {
  for (const d of [doctor(), null]) {
    const v = byId(buildChecklist({ doctor: d, google: null, devices: [], connected: true }), 'voice')
    assert.doesNotMatch(v.body, /computer/i)
    assert.match(v.body, /hey iris/i)
  }
})
