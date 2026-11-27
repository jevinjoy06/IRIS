// R2-02 Q3: Inbox formatting, the capture-window chip guess, and the quick-capture controller (all faked; no window).
import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { dueLabel, chipText, canUndo, sortInbox, ago, targetLabel, statusLabel } from '../src/lib/capture.js'

const require = createRequire(import.meta.url)
const { previewChip } = require('../electron/lib/capturePreview.js')
const { createQuickCapture, httpBase } = require('../electron/lib/quickcapture.js')

test('dueLabel keeps the hub wall-clock day and time', () => {
  assert.equal(dueLabel('2026-11-26T17:00:00-06:00'), 'Thu 17:00')
  assert.equal(dueLabel('2026-11-26', true), 'Thu 11/26')
  assert.equal(dueLabel(null), '')
  assert.equal(dueLabel('soon'), '')
})

test('chipText and labels tolerate junk', () => {
  assert.equal(chipText({ kind: 'task', due: '2026-11-26T17:00:00-06:00' }), 'Task, Thu 17:00')
  assert.equal(chipText({ kind: 'weird' }), 'Note')
  assert.equal(chipText(null), 'Note')
  assert.equal(targetLabel('google_tasks'), 'Google Tasks')
  assert.equal(statusLabel('undone'), 'Undone')
})

test('only a filed capture can be undone', () => {
  assert.equal(canUndo({ id: 1, status: 'routed' }), true)
  assert.equal(canUndo({ id: 1, status: 'undone' }), false)
  assert.equal(canUndo({ id: 1, status: 'failed' }), false)
  assert.equal(canUndo(null), false)
})

test('sortInbox is newest first and drops bad rows', () => {
  const out = sortInbox([{ id: 1, created: 10 }, null, { id: 'x' }, { id: 2, created: 30 }, { id: 3, created: 20 }])
  assert.deepEqual(out.map((r) => r.id), [2, 3, 1])
  assert.deepEqual(sortInbox(undefined), [])
})

test('ago words', () => {
  const now = 1_000_000_000
  assert.equal(ago(now / 1000 - 5, now), 'just now')
  assert.equal(ago(now / 1000 - 300, now), '5 min ago')
  assert.equal(ago(now / 1000 - 7300, now), '2 h ago')
  assert.equal(ago(0, now), '')
})

test('previewChip: the acceptance phrase becomes Task, Thu 17:00', () => {
  assert.deepEqual(previewChip('lab report due thu 5pm'), { kind: 'task', label: 'Task, Thu 17:00' })
  assert.equal(previewChip('lunch with Sam tomorrow at noon', new Date(2026, 10, 19)).label, 'Event, Fri 12:00')
  assert.equal(previewChip('the moon is made of rock').label, 'Note')
  assert.equal(previewChip('').label, '')
  assert.equal(previewChip('call mom 13pm').kind, 'note')
})

function harness({ responses = [], token = 'tok' } = {}) {
  const calls = []
  const shortcuts = new Map()
  const handlers = new Map()
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    const r = responses.shift() || { status: 200, body: { ok: true, capture: { id: 7, kind: 'task', status: 'routed' } } }
    return { ok: r.status < 400, status: r.status, json: async () => r.body }
  }
  const qc = createQuickCapture({
    BrowserWindow: class {}, screen: {}, fetchImpl,
    globalShortcut: { register: (a, fn) => { shortcuts.set(a, fn); return true } },
    getHubUrl: () => 'ws://hub.local:7865/ws', getToken: () => token, htmlPath: 'x.html', preloadPath: 'p.js',
  })
  const ipc = { handle: (c, fn) => handlers.set(c, fn), on: (c, fn) => handlers.set(c, fn) }
  return { qc, calls, shortcuts, handlers, ipc }
}

test('register binds Ctrl+Shift+Space and the IPC channels', () => {
  const h = harness()
  assert.equal(h.qc.register(h.ipc), true)
  assert.ok(h.shortcuts.has('Control+Shift+Space'))
  assert.deepEqual([...h.handlers.keys()].sort(), ['iris:capture-close', 'iris:capture-preview', 'iris:capture-submit', 'iris:capture-undo'])
})

test('a taken hotkey is reported, not thrown', () => {
  const logs = []
  const qc = createQuickCapture({ BrowserWindow: class {}, screen: {}, globalShortcut: { register: () => false }, getHubUrl: () => '', htmlPath: '', preloadPath: '', log: (m) => logs.push(m) })
  assert.equal(qc.register({ handle() {}, on() {} }), false)
  assert.match(logs[0], /taken by another app/)
})

test('submit posts to the hub with the owner token and source=hotkey', async () => {
  const h = harness()
  const r = await h.qc.submit('  lab report due thu 5pm  ')
  assert.equal(r.ok, true)
  assert.equal(r.capture.id, 7)
  assert.equal(h.calls[0].url, 'http://hub.local:7865/api/capture')
  assert.equal(h.calls[0].init.headers.Authorization, 'Bearer tok')
  assert.deepEqual(JSON.parse(h.calls[0].init.body), { text: 'lab report due thu 5pm', source: 'hotkey' })
})

test('submit validates input before any network call', async () => {
  const h = harness()
  assert.equal((await h.qc.submit('   ')).ok, false)
  assert.equal((await h.qc.submit(42)).ok, false)
  assert.equal((await h.qc.submit('x'.repeat(1001))).ok, false)
  assert.equal(h.calls.length, 0)
})

test('submit reports auth failure and an unfiled capture plainly', async () => {
  const h = harness({ responses: [{ status: 401, body: {} }, { status: 200, body: { ok: false, capture: { id: 3, status: 'failed' } } }] })
  const a = await h.qc.submit('hi')
  assert.equal(a.ok, false)
  assert.match(a.error, /not signed in/)
  const b = await h.qc.submit('hi')
  assert.equal(b.ok, false)
  assert.equal(b.capture.id, 3)
  assert.match(b.error, /could not be filed/)
})

test('undo only takes a positive integer id and posts to the undo route', async () => {
  const h = harness({ responses: [{ status: 200, body: { ok: true, capture: { id: 7, status: 'undone' } } }] })
  assert.equal((await h.qc.undo('7; drop')).ok, false)
  assert.equal(h.calls.length, 0)
  const r = await h.qc.undo(7)
  assert.equal(r.ok, true)
  assert.equal(h.calls[0].url, 'http://hub.local:7865/api/capture/7/undo')
})

test('network failure becomes a message, never a throw', async () => {
  const qc = createQuickCapture({
    BrowserWindow: class {}, screen: {}, globalShortcut: {}, htmlPath: '', preloadPath: '', getHubUrl: () => 'ws://h:1/ws',
    fetchImpl: async () => { throw new Error('ECONNREFUSED') },
  })
  const r = await qc.submit('hi')
  assert.equal(r.ok, false)
  assert.match(r.error, /Could not reach the hub/)
})

test('httpBase maps ws to http and rejects junk', () => {
  assert.equal(httpBase('wss://h.example/ws'), 'https://h.example')
  assert.equal(httpBase('nonsense'), null)
})
