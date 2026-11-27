// R2-13 U2: About view logic and the updater wrapper (fake updater; never the network).
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import { skew, parseChangelog, rollbackState, savedText, resultText, updateText, channelOf, channelText, pairingState, labsLine, diagnosticsText } from '../src/lib/about.js'

const require = createRequire(import.meta.url)
const { createUpdates, whyOff } = require('../electron/lib/updates.js')

test('skew: match, minor mismatch, major mismatch, too-old app, protocol, missing', () => {
  const hub = (o) => ({ version: '1.2.0', protocol: 1, min_client_version: '1.0.0', ...o })
  assert.equal(skew('1.2.3', hub()).level, 'ok')
  assert.equal(skew('1.1.0', hub()).level, 'warn')
  assert.equal(skew('2.0.0', hub()).level, 'error')
  assert.equal(skew('1.2.0', hub({ min_client_version: '1.3.0' })).level, 'error')
  assert.equal(skew('1.2.0', hub({ protocol: 2 })).level, 'error')
  assert.equal(skew('1.2.0', null).level, 'unknown')
  assert.equal(skew('1.2.0', {}).level, 'unknown')
})

test('parseChangelog reads releases and bullets and ignores the rest', () => {
  const r = parseChangelog('# Title\n\nintro\n## 1.1.0\n- one\n* two\ntext\n## 1.0.0\n- old\n## empty\n')
  assert.deepEqual(r, [{ version: '1.1.0', items: ['one', 'two'] }, { version: '1.0.0', items: ['old'] }])
  assert.deepEqual(parseChangelog(null), [])
  assert.equal(parseChangelog('## a\n- 1\n## b\n- 2', { maxReleases: 1 }).length, 1)
})

test('the bundled CHANGELOG.md parses into at least one release', () => {
  const raw = fs.readFileSync(new URL('../CHANGELOG.md', import.meta.url), 'utf8')
  const rel = parseChangelog(raw)
  assert.ok(rel.length >= 1 && rel[0].items.length >= 3)
})

test('rollbackState explains why it is unavailable', () => {
  const v = { lkg: [{ id: 'lkg', created: 1 }], supervised: true, rollback: { pending: false } }
  assert.deepEqual(rollbackState(v), { can: true, why: '' })
  assert.match(rollbackState({ ...v, supervised: false }).why, /iris-hub rollback/)
  assert.match(rollbackState({ ...v, lkg: [] }).why, /no last-known-good/)
  assert.match(rollbackState({ ...v, rollback: { pending: true } }).why, /already waiting/)
  assert.equal(rollbackState(null).can, false)
})

test('savedText, resultText, updateText', () => {
  const now = 1_000_000 * 1000
  assert.equal(savedText(1_000_000 - 90000, now), 'saved 1 d ago')
  assert.equal(savedText(null, now), 'saved at an unknown time')
  assert.match(resultText({ ok: true }), /finished/)
  assert.match(resultText({ ok: false, error: 'disk full' }), /did not finish. disk full/)
  assert.equal(resultText(null), '')
  assert.match(updateText({ state: 'disabled', reason: 'x' }), /off: x/)
  assert.match(updateText({ state: 'downloaded', version: '1.2.0' }), /1\.2\.0 is ready/)
  assert.match(updateText(null), /not available/)
})

test('updates stay off, say why, and never load the updater', async () => {
  let loaded = 0
  const u = createUpdates({ enabled: false, reason: 'unsigned', loadUpdater: () => { loaded++; return {} } })
  assert.deepEqual(u.status(), { state: 'disabled', reason: 'unsigned' })
  assert.deepEqual(await u.check(), { state: 'disabled', reason: 'unsigned' })
  assert.equal(loaded, 0)
})

test('enabled updates track the updater events and survive a failed check', async () => {
  const handlers = {}
  const fake = { on: (e, fn) => { handlers[e] = fn }, checkForUpdates: async () => handlers['update-available']({ version: '1.3.0' }) }
  const u = createUpdates({ enabled: true, loadUpdater: () => fake })
  assert.equal(u.status().state, 'idle')
  assert.deepEqual(await u.check(), { state: 'available', version: '1.3.0' })
  handlers['update-downloaded']({ version: '1.3.0' })
  assert.equal(u.status().state, 'downloaded')
  const logs = []
  const bad = createUpdates({ enabled: true, loadUpdater: () => ({ on() {}, checkForUpdates: async () => { throw new Error('offline') } }), log: (m) => logs.push(m) })
  assert.equal((await bad.check()).state, 'error')
  assert.match(logs[0], /offline/)
})

test('whyOff gives the first blocking reason', () => {
  assert.match(whyOff({ flag: false, packaged: true }), /code-signed/)
  assert.match(whyOff({ flag: true, packaged: false }), /development/)
  assert.match(whyOff({ flag: true, packaged: true, autoUpdate: false }), /auto_update/)
  assert.match(whyOff({ flag: true, packaged: true, envOff: true }), /IRIS_NO_UPDATE/)
  assert.equal(whyOff({ flag: true, packaged: true }), '')
})

test('update channel is read from the version suffix', () => {
  assert.equal(channelOf('1.1.0-rc.2'), 'preview')
  assert.equal(channelOf('v1.0.0'), 'stable')
  assert.equal(channelOf(undefined), 'stable')
  assert.match(channelText('1.1.0-rc.2'), /^Preview/)
  assert.match(channelText('1.0.0'), /^Normal/)
})

test('pairingState: ok, different hub, unrecorded pin, unreachable', () => {
  const id = { hub_id: 'h1', words: ['red', 'fox', 'ten', 'oak', 'extra'] }
  const ok = pairingState(id, 'h1')
  assert.equal(ok.level, 'ok')
  assert.deepEqual(ok.words, ['red', 'fox', 'ten', 'oak'])
  assert.equal(pairingState(id, 'h2').level, 'error')
  assert.equal(pairingState(id, null).level, 'warn')
  assert.equal(pairingState(null, 'h1').level, 'unknown')
  assert.deepEqual(pairingState({ hub_id: 'h1', words: 'x' }, 'h1').words, [])
})

test('labsLine covers on, off and unknown', () => {
  assert.match(labsLine({ known: true, enabled: true }), /^On/)
  assert.match(labsLine({ known: true, enabled: false }), /^Off/)
  assert.match(labsLine({ known: false }), /no Labs/)
  assert.match(labsLine(null), /no Labs/)
})

test('diagnosticsText states facts and leaks no address or key', () => {
  const t = diagnosticsText({
    appVersion: '1.0.0', hub: { version: '1.0.0' }, compat: { level: 'ok' }, update: { state: 'disabled' },
    labs: { known: true, enabled: false }, pairing: { level: 'ok', words: ['red', 'fox'] }, nowIso: '2026-11-21T00:00:00Z',
  })
  assert.match(t, /IRIS Client: 1\.0\.0 \(normal channel\)/)
  assert.match(t, /Hub: 1\.0\.0/)
  assert.match(t, /Versions agree: yes/)
  assert.match(t, /safety words: red fox/)
  assert.doesNotMatch(t, /https?:|token|\d+\.\d+\.\d+\.\d+:\d+/i)
  assert.match(diagnosticsText({}), /Hub: not reachable/)
})

test('safetyWordsLine names the words so they are never a bare row (b10 QA)', async () => {
  const { safetyWordsLine } = await import('../src/lib/about.js')
  assert.equal(safetyWordsLine(['a', 'b']), 'Safety words: a · b')
  assert.equal(safetyWordsLine([]), '')
  assert.equal(safetyWordsLine(null), '')
})
