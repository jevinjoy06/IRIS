import test from 'node:test'
import assert from 'node:assert/strict'
import { dotState, sideDown, summaryIssues, DOT } from '../src/lib/healthDot.js'
import { confirmOk, restoreState, sizeText, keysText, resultText, RETENTION_CHOICES } from '../src/lib/backups.js'

const chk = (id, state, side, words = 'w') => ({ id, state, side, words })
const good = { overall: 'ok', checks: [chk('hub', 'ok', 'hub'), chk('model', 'ok', 'model'), chk('update', 'info', 'update')] }
const ollamaDown = { overall: 'bad', checks: [chk('hub', 'ok', 'hub'), chk('model', 'bad', 'model', 'The hub is running, but Ollama is not answering.')] }

test('dot is green when the hub summary is healthy, red when Ollama is down but the hub answers', () => {
  assert.equal(dotState({ connected: true, issues: [], summary: good }), DOT.ok)
  assert.equal(dotState({ connected: true, issues: [], summary: ollamaDown }), DOT.problem)
  assert.equal(dotState({ connected: true, issues: [], summary: { checks: [chk('disk', 'warn', 'disk')] } }), DOT.attention)
})

test('which side is down: the link from this device, or the hub side', () => {
  const link = sideDown({ connected: false, summary: null })
  assert.equal(link.side, 'link')
  assert.match(link.text, /This device can.t reach the hub/)
  assert.match(link.text, /hub PC itself may be fine/)
  const model = sideDown({ connected: true, summary: ollamaDown })
  assert.equal(model.side, 'model')
  assert.match(model.text, /connected to the hub/)
  assert.equal(sideDown({ connected: true, summary: good }), null)
})

test('a stale summary is ignored while disconnected (offline wins) and junk summaries are harmless', () => {
  assert.equal(dotState({ connected: false, issues: [], summary: ollamaDown }), DOT.offline)
  assert.deepEqual(summaryIssues(null), [])
  assert.deepEqual(summaryIssues({ checks: 'x' }), [])
  assert.deepEqual(summaryIssues({ checks: [null, { state: 'bad' }] }), [])
})

test('restore needs the typed word, a supervisor and at least one backup', () => {
  assert.equal(confirmOk('restore'), true)
  assert.equal(confirmOk('  Restore '), true)
  for (const bad of ['', 'rest', 'yes', 'restore it', null, undefined]) assert.equal(confirmOk(bad), false)
  assert.equal(restoreState(null).can, false)
  assert.equal(restoreState({ supervised: false, backups: [{}] }).can, false)
  assert.match(restoreState({ supervised: false, backups: [{}] }).why, /supervisor/)
  assert.equal(restoreState({ supervised: true, pending: true, backups: [{}] }).can, false)
  assert.equal(restoreState({ supervised: true, backups: [] }).can, false)
  assert.equal(restoreState({ supervised: true, backups: [{ name: 'a' }] }).can, true)
})

test('backup rows are worded plainly', () => {
  assert.equal(sizeText(2048), '2 KB')
  assert.equal(sizeText(5 * 1024 * 1024), '5.0 MB')
  assert.equal(sizeText(-1), 'unknown size')
  assert.match(keysText({ contains_keys: false }), /No keys/)
  assert.match(keysText({ contains_keys: true }), /Includes/)
  assert.match(resultText({ ok: false, error: 'x' }), /left as it was/)
  assert.ok(RETENTION_CHOICES.some((c) => c.value === 0))
})
