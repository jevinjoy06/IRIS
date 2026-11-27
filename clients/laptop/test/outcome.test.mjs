import test from 'node:test'
import assert from 'node:assert/strict'
import {
  OUTCOMES, outcomeMeta, outcomeOfEvent, outcomeOfRest, settleStep, stepStatusOf, isDeclinedText,
} from '../src/lib/outcome.js'

test('each outcome has a distinct calm treatment', () => {
  const labels = new Set(OUTCOMES.map((o) => outcomeMeta(o).label))
  assert.equal(labels.size, OUTCOMES.length)
  assert.equal(outcomeMeta('done').tone, 'ok')
  assert.equal(outcomeMeta('partial').tone, 'warn')
  assert.equal(outcomeMeta('declined').tone, 'plain') // neutral, not an alarm
  assert.equal(outcomeMeta('declined').label, 'You declined')
  assert.equal(outcomeMeta('failed').tone, 'fail')
  assert.equal(outcomeMeta('cancelled').tone, 'plain')
  assert.equal(outcomeMeta('timed_out').tone, 'plain')
})

test('event outcome is taken from the hub', () => {
  for (const o of OUTCOMES) {
    assert.equal(outcomeOfEvent({ kind: 'task_finished', ok: o === 'done', outcome: o }), o)
    assert.equal(outcomeOfEvent({ kind: 'task_failed', ok: false, data: { outcome: o } }), o)
  }
})

test('legacy events never turn a failure into a success', () => {
  assert.equal(outcomeOfEvent({ kind: 'task_finished', ok: true }), 'done')
  assert.equal(outcomeOfEvent({ kind: 'task_finished', ok: false }), 'failed')
  assert.equal(outcomeOfEvent({ kind: 'task_failed', data: { cancelled: true } }), 'cancelled')
  assert.equal(outcomeOfEvent({ kind: 'task_failed', data: { reason: 'time' } }), 'timed_out')
  assert.equal(outcomeOfEvent({ kind: 'task_failed' }), 'failed')
})

test('REST rows', () => {
  assert.equal(outcomeOfRest({ status: 'finished', outcome: 'declined' }), 'declined')
  assert.equal(outcomeOfRest({ status: 'running' }), 'running')
  assert.equal(outcomeOfRest({ status: 'failed' }), 'failed')
  assert.equal(outcomeOfRest({ status: 'finished' }), 'done')
  assert.equal(outcomeOfRest({ status: 'finished', outcome: 'bogus' }), 'done')
})

test('declined steps are neutral, real failures are not', () => {
  assert.equal(stepStatusOf({ ok: false, detail: 'user declined — not executed' }), 'declined')
  assert.equal(stepStatusOf({ ok: false, detail: 'Access is denied' }), 'fail')
  assert.equal(stepStatusOf({ ok: true, detail: 'x' }), 'ok')
  // the real hub puts the summary in title and flags denials in data
  assert.equal(stepStatusOf({ ok: false, title: 'user declined — not executed' }), 'declined')
  assert.equal(stepStatusOf({ ok: false, title: 'x', data: { declined: true } }), 'declined')
  assert.ok(isDeclinedText('confirmation timed out — not executed'))
})

test('running steps settle according to the outcome', () => {
  assert.equal(settleStep('running', 'failed'), 'fail')
  assert.equal(settleStep('running', 'cancelled'), 'muted')
  assert.equal(settleStep('running', 'timed_out'), 'muted')
  assert.equal(settleStep('running', 'done'), 'ok')
  assert.equal(settleStep('fail', 'done'), 'fail')
})
