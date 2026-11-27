// R2-07 L1: Ctrl+Shift+L capture controller. Fakes for the capturer and shortcut; no window, no screen.
import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { createLookHere, isPrivate, pickSource } = require('../electron/lib/lookhere.js')

const thumb = (bytes = 'jpegdata') => ({ isEmpty: () => false, toJPEG: () => Buffer.from(bytes) })
const src = (name, id = name, t = thumb()) => ({ id, name, thumbnail: t })

function harness(sources, { ownIds = [] } = {}) {
  const events = []
  const reads = { thumbs: 0 }
  let clock = 10_000
  const list = (sources === 'boom' ? [] : sources).map((s) => ({ ...s, thumbnail: { isEmpty: () => false, toJPEG: (...a) => { reads.thumbs++; return s.thumbnail.toJPEG(...a) } } }))
  const shortcuts = new Map()
  const look = createLookHere({
    globalShortcut: { register: (a, fn) => { shortcuts.set(a, fn); return true } },
    desktopCapturer: { getSources: async () => { if (sources === 'boom') throw new Error('denied'); return list } },
    getOwnIds: () => ownIds, onEvent: (e) => events.push(e), now: () => clock, flash: () => { events.push({ state: 'flash' }) },
  })
  return { look, events, reads, shortcuts, tick: (ms) => { clock += ms } }
}

test('registers Ctrl+Shift+L', () => {
  const h = harness([])
  assert.equal(h.look.register(), true)
  assert.ok(h.shortcuts.has('Control+Shift+L'))
})

test('captures the front window as base64 JPEG and flashes', async () => {
  const h = harness([src('Lecture 5 - Slides.pdf')])
  const r = await h.look.look()
  assert.equal(r.state, 'captured')
  assert.equal(r.window, 'Lecture 5 - Slides.pdf')
  assert.equal(Buffer.from(r.image_b64, 'base64').toString(), 'jpegdata')
  assert.deepEqual(h.events.map((e) => e.state), ['flash', 'captured'])
})

test('a private window is refused and its picture is never even read', async () => {
  for (const name of ['1Password - Vault', 'Chase Online Banking - Chrome', 'My Bank Statement', 'PayPal']) {
    const h = harness([src(name)])
    const r = await h.look.look()
    assert.equal(r.state, 'refused', name)
    assert.equal(r.image_b64, undefined)
    assert.equal(h.reads.thumbs, 0, 'thumbnail must not be encoded for a private window')
    assert.equal(h.events.some((e) => e.state === 'flash'), false)
  }
})

test('IRIS own windows and untitled ones are skipped', async () => {
  const h = harness([src('IRIS'), src('IRIS quick capture'), src('   '), src('self', 'mine'), src('Terminal')], { ownIds: ['mine'] })
  assert.equal((await h.look.look()).window, 'Terminal')
  assert.equal(pickSource([src('IRIS')]), null)
})

test('only IRIS windows open gives a plain error, not a crash', async () => {
  const h = harness([src('IRIS')])
  const r = await h.look.look()
  assert.equal(r.state, 'error')
  assert.match(r.message, /no other window/)
})

test('capturer failure and empty thumbnails are reported', async () => {
  assert.equal((await harness('boom').look.look()).state, 'error')
  const empty = { id: 'e', name: 'Notes', thumbnail: { isEmpty: () => true, toJPEG: () => Buffer.alloc(0) } }
  const events = []
  const look = createLookHere({ globalShortcut: {}, desktopCapturer: { getSources: async () => [empty] }, onEvent: (e) => events.push(e), now: () => 1e6 })
  assert.equal((await look.look()).state, 'error')
})

test('hotkey mashing is ignored inside the cooldown', async () => {
  const h = harness([src('Notes')])
  assert.equal((await h.look.look()).state, 'captured')
  assert.equal((await h.look.look()).state, 'ignored')
  h.tick(2000)
  assert.equal((await h.look.look()).state, 'captured')
})

test('a throwing event handler or flash never breaks the capture', async () => {
  const look = createLookHere({
    globalShortcut: {}, desktopCapturer: { getSources: async () => [src('Notes')] }, now: () => 1e6,
    onEvent: () => { throw new Error('renderer gone') }, flash: () => { throw new Error('no display') },
  })
  assert.equal((await look.look()).state, 'captured')
})

test('isPrivate matches case-insensitively and honours extra entries', () => {
  assert.equal(isPrivate('BITWARDEN'), true)
  assert.equal(isPrivate('Calculus homework'), false)
  assert.equal(isPrivate('Payroll portal', ['payroll']), true)
  assert.equal(isPrivate(''), false)
})
