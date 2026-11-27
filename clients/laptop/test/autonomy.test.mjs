import test from 'node:test'
import assert from 'node:assert/strict'
import {
  LEVELS, clampLevel, maxLevel, normalizeState, plainText, describeAudit, inferType, initialSlices, applyAutonomyMessage, domainLabel,
} from '../src/lib/autonomy.js'

const risky = { id: 'outbound', level: 'L1', max: 'L2', risky: true }
const web = { id: 'web', level: 'L3', max: 'L3' }

test('risky domain is capped at L2 (also when the hub omits max), others reach L3', () => {
  assert.equal(maxLevel(risky), 'L2')
  assert.equal(maxLevel({ id: 'x', risky: true }), 'L2')
  assert.equal(clampLevel(risky, 'L3'), 'L2')
  assert.equal(clampLevel(web, 'L3'), 'L3')
  assert.equal(clampLevel(web, 'bogus'), 'L0')
  assert.equal(clampLevel(web, undefined), 'L0')
  assert.equal(LEVELS.length, 4)
})

test('normalizeState tolerates junk and keeps hub rows', () => {
  assert.deepEqual(normalizeState(null), { paused: false, byEnv: false, domains: [], grants: [], executor: { enabled: false, byEnv: false } })
  const s = normalizeState({ paused: { paused: true, by_env: true }, domains: [web, null, { nope: 1 }], grants: [{ id: 'g' }] })
  assert.equal(s.paused, true)
  assert.equal(s.byEnv, true)
  assert.equal(s.domains.length, 1)
  assert.equal(domainLabel('mcp:foo'), 'mcp:foo')
})

test('plainText strips bidi and control characters and bounds length; links stay inert text', () => {
  assert.equal(plainText('a‮b\u0000c​d'), 'abcd')
  assert.equal(plainText('[x](https://evil.example)'), '[x](https://evil.example)')
  assert.equal(plainText('x'.repeat(1000), 10), 'xxxxxxxxxx...')
  assert.equal(plainText(null), '')
  assert.equal(plainText({ a: 1 }), '{"a":1}')
})

test('describeAudit labels rows and flags untrusted ones', () => {
  const d = describeAudit({ seq: 3, ts: '2026-11-20T10:00:30.000', actor: 'iris', action: 'intent:web_fetch', object_id: 'web_fetch', taint: 'strict', detail: { t: 'x‮' } })
  assert.match(d.line, /^IRIS: about to web fetch web_fetch$/)
  assert.equal(d.tainted, true)
  assert.equal(d.detail, '{"t":"x"}')
  assert.equal(describeAudit({ actor: 'user', action: 'dial_change', taint: 'none' }).tainted, false)
})

test('inferType handles bus payloads without a type', () => {
  assert.equal(inferType({ type: 'digest' }), 'digest')
  assert.equal(inferType({ goal: { id: 'g' } }), 'goal')
  assert.equal(inferType({ paused: true }), 'autonomy')
  assert.equal(inferType({ random: 1 }), null)
  assert.equal(inferType(null), null)
})

test('store slices: every refresh type has a slice and a reducer', () => {
  let s = initialSlices()
  for (const k of ['autonomy', 'goals', 'approvals', 'digest', 'quarantine', 'undo']) assert.ok(k in s, k)
  s = applyAutonomyMessage(s, { goal: { id: 'g1', title: 'A', status: 'active' } })
  s = applyAutonomyMessage(s, { goal: { id: 'g1', title: 'A', status: 'done' } })
  assert.equal(s.goals.length, 1)
  assert.equal(s.goals[0].status, 'done')
  s = applyAutonomyMessage(s, { type: 'approval', approval: { id: 'a1', status: 'pending' } })
  assert.equal(s.approvals.length, 1)
  s = applyAutonomyMessage(s, { type: 'approval_result', id: 'a1', ok: false })
  assert.equal(s.approvals.length, 1, 'a failed answer leaves the card')
  s = applyAutonomyMessage(s, { type: 'approval_result', id: 'a1', ok: true })
  assert.equal(s.approvals.length, 0)
  s = applyAutonomyMessage(s, { type: 'quarantine', item: { id: 'q1', status: 'pending' } })
  assert.equal(s.quarantine.length, 1)
  s = applyAutonomyMessage(s, { type: 'quarantine', item: { id: 'q1', status: 'promoted' } })
  assert.equal(s.quarantine.length, 0)
  s = applyAutonomyMessage(s, { type: 'digest', digest: { id: 'd' } })
  assert.equal(s.digest.id, 'd')
  s = applyAutonomyMessage(s, { type: 'undo', undo: { id: 'u', text: 't' } })
  assert.equal(s.undo.id, 'u')
  s = applyAutonomyMessage(s, { type: 'undo', undo: null })
  assert.equal(s.undo, null)
  const before = s
  assert.equal(applyAutonomyMessage(s, { type: 'nothing' }), before)
  s = applyAutonomyMessage(s, { paused: true })
  assert.equal(s.autonomy.paused, true)
  assert.equal(s.autonomy.rev, 1)
})
