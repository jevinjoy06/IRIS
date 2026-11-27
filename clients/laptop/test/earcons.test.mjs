import { test } from 'node:test'
import assert from 'node:assert/strict'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const E = await import(pathToFileURL(path.join(ROOT, 'src/lib/earcons.js')).href)

test('every cue synthesises finite, bounded, non-silent samples', () => {
  for (const n of E.NAMES) {
    const s = E.earconSamples(n)
    assert.ok(s.length > 1000, n)
    let peak = 0
    for (const v of s) {
      assert.ok(Number.isFinite(v))
      peak = Math.max(peak, Math.abs(v))
    }
    assert.ok(peak > 0.05 && peak <= 0.26, `${n} peak ${peak}`)
  }
  assert.throws(() => E.earconSamples('nope'))
})

test('cue lengths match the Python synth (24 kHz)', () => {
  assert.equal(E.earconSamples('wake').length, Math.floor(24000 * 0.07) + Math.floor(24000 * 0.09))
  assert.equal(E.earconSamples('error').length, Math.floor(24000 * 0.12) + Math.floor(24000 * 0.18))
})

test('earconForChange: rising edges only', () => {
  const idle = { hubState: 'idle', working: false, streaming: false, replyError: false }
  assert.equal(E.earconForChange(idle, { ...idle, hubState: 'listening' }), 'wake')
  assert.equal(E.earconForChange({ ...idle, hubState: 'listening' }, idle), 'end')
  assert.equal(E.earconForChange(idle, { ...idle, working: true }), 'working')
  assert.equal(E.earconForChange({ ...idle, working: true }, { ...idle, working: true }), null)
  assert.equal(E.earconForChange({ ...idle, streaming: true }, idle), 'done')
  assert.equal(E.earconForChange({ ...idle, streaming: true }, { ...idle, replyError: true }), 'error')
  assert.equal(E.earconForChange(idle, idle), null)
  assert.equal(E.earconForChange(null, idle), null)
})

test('installEarcons plays on change, honours the pref, and unsubscribes', () => {
  let state = { hubState: 'idle', working: false, streaming: false, replyError: false, prefs: { earcons: true } }
  const subs = new Set()
  const subscribe = (l) => (subs.add(l), () => subs.delete(l))
  const emit = (patch) => {
    state = { ...state, ...patch }
    subs.forEach((l) => l())
  }
  const played = []
  const off = E.installEarcons({ subscribe, getState: () => state, play: (n) => played.push(n) })
  emit({ hubState: 'listening' })
  emit({ hubState: 'idle' })
  assert.deepEqual(played, ['wake', 'end'])
  emit({ prefs: { earcons: false } })
  emit({ hubState: 'listening' })
  assert.deepEqual(played, ['wake', 'end'])
  off()
  assert.equal(subs.size, 0)
})

test('player without WebAudio is a silent no-op', () => {
  assert.equal(E.createPlayer(null)('wake'), false)
})
