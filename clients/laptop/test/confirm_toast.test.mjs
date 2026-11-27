import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
const require = createRequire(import.meta.url)
const { toastActionsAllowed, buildToast, answerForAction } = require('../electron/lib/confirmToast.js')

test('actions only for exactly one pending card of an ordinary risk class', () => {
  assert.equal(toastActionsAllowed({ risk: 'none', pendingCount: 1 }), true)
  assert.equal(toastActionsAllowed({ risk: 'medium', pendingCount: 1 }), true)
  assert.equal(toastActionsAllowed({ risk: 'none', pendingCount: 2 }), false)
  assert.equal(toastActionsAllowed({ risk: 'none', pendingCount: 0 }), false)
})

test('never for destructive/outbound/spend, unknown risk, or forever-gated', () => {
  for (const risk of ['destructive', 'outbound', 'spend', 'weird', null, undefined])
    assert.equal(toastActionsAllowed({ risk, pendingCount: 1 }), false)
  assert.equal(toastActionsAllowed({ risk: 'none', pendingCount: 1, foreverGated: true }), false)
})

test('toast shows tool and risk only, never the command, and has Approve/Deny when allowed', () => {
  const t = buildToast({ requestId: 'r1', tool: 'open_app', risk: 'none', pendingCount: 1, command: 'SECRET body' })
  assert.deepEqual(t.actions.map((a) => a.text), ['Approve', 'Deny'])
  assert.ok(!t.body.includes('SECRET'))
  assert.equal(buildToast({ requestId: 'r', tool: 'x', risk: 'destructive', pendingCount: 1 }).actions.length, 0)
})

test('answers fail closed: only action 0 of a two-button toast approves', () => {
  const t = buildToast({ requestId: 'r1', tool: 'a', risk: 'none', pendingCount: 1 })
  assert.equal(answerForAction(0, t).approved, true)
  assert.equal(answerForAction(1, t).approved, false)
  assert.equal(answerForAction(7, t).approved, false)
  const none = buildToast({ requestId: 'r1', tool: 'a', risk: 'spend', pendingCount: 1 })
  assert.equal(answerForAction(0, none).approved, false)
})
