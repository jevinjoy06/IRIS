import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { registerPresenceKey, validateChord, resolveChord, DEFAULT_CHORD } = require('../electron/lib/presenceKey.js')

function fakeShortcut() {
  const reg = {}
  return { reg, register: (a, fn) => { reg[a] = fn; return true } }
}

test('default chord is Control+Alt+Enter and is valid', () => {
  assert.equal(resolveChord(undefined), DEFAULT_CHORD)
  assert.equal(DEFAULT_CHORD, 'Control+Alt+Enter')
  assert.ok(validateChord(DEFAULT_CHORD))
})

test('a single key, a single modifier, or junk is never accepted as a chord (falls back to the default)', () => {
  for (const bad of ['Enter', 'Control+Enter', 'Control+Alt', 'Control+Alt+A+B', 'Control++A', 42, {}, 'x'.repeat(50)]) {
    assert.equal(validateChord(bad), false, String(bad))
    assert.equal(resolveChord(bad), DEFAULT_CHORD)
  }
})

test('an empty chord switches the key off and registers nothing', () => {
  const gs = fakeShortcut()
  const r = registerPresenceKey({ globalShortcut: gs, chord: '', send: () => assert.fail('no send') })
  assert.equal(r.ok, false); assert.equal(r.reason, 'disabled'); assert.deepEqual(Object.keys(gs.reg), [])
})

test('presses are rate limited to one per 5 s and send no arguments', () => {
  const gs = fakeShortcut()
  let t = 1000
  const calls = []
  const r = registerPresenceKey({ globalShortcut: gs, send: (...a) => calls.push(a), now: () => t })
  assert.ok(r.ok)
  const press = gs.reg[DEFAULT_CHORD]
  press(); t += 1000; press(); t += 3000; press()    // 0 s, +1 s, +4 s
  assert.equal(calls.length, 1)
  t += 1500; press()                                   // +5.5 s
  assert.equal(calls.length, 2)
  assert.deepEqual(calls[0], [])
})

test('a taken chord or a throwing register is reported, never thrown', () => {
  assert.equal(registerPresenceKey({ globalShortcut: { register: () => false }, send() {} }).reason, 'taken')
  const r = registerPresenceKey({ globalShortcut: { register: () => { throw new Error('boom') } }, send() {} })
  assert.equal(r.ok, false); assert.equal(r.reason, 'boom')
})
