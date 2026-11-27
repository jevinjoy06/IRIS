// R2-05 A3: Assignments formatting and the add-form body.
import test from 'node:test'
import assert from 'node:assert/strict'
import { dueText, urgency, toneOf, groups, addBody, statusBody, sourceLabel } from '../src/lib/assignments.js'

const NOW = new Date(2026, 10, 20, 12, 0).getTime()      // local Fri 12:00
const at = (d, h = 17, m = 0) => new Date(2026, 10, d, h, m).getTime() / 1000

test('dueText in plain words', () => {
  assert.equal(dueText(at(20, 17), NOW), 'due today 17:00')
  assert.equal(dueText(at(20, 9), NOW), 'overdue, was due 09:00')
  assert.equal(dueText(at(18, 17), NOW), 'overdue by 2 days')
  assert.equal(dueText(at(21, 8), NOW), 'due tomorrow 08:00')
  assert.equal(dueText(at(24, 23, 59), NOW), 'due Tue 23:59')
  assert.equal(dueText(at(30, 10), NOW), 'due 11/30 10:00')
  assert.equal(dueText(null, NOW), 'no due date')
  assert.equal(dueText('x', NOW), 'no due date')
})

test('urgency and tone', () => {
  assert.equal(urgency(at(19), NOW), 'overdue')
  assert.equal(urgency(at(21), NOW), 'soon')
  assert.equal(urgency(at(29), NOW), 'later')
  assert.deepEqual(['overdue', 'soon', 'later'].map(toneOf), ['fail', 'warn', 'plain'])
})

test('groups split overdue / week / later, sorted, junk dropped, empty groups omitted', () => {
  const g = groups([{ id: 3, due: at(29) }, { id: 1, due: at(19) }, { id: 2, due: at(22) }, { id: 'x', due: 1 }, null, { id: 4, due: at(21) }], NOW)
  assert.deepEqual(g.map(([id, , rows]) => [id, rows.map((r) => r.id)]), [['overdue', [1]], ['week', [4, 2]], ['later', [3]]])
  assert.deepEqual(groups(undefined, NOW), [])
  assert.deepEqual(groups([{ id: 1, due: at(22) }], NOW).map((x) => x[0]), ['week'])
})

test('addBody validates and builds an offset-bearing ISO due', () => {
  const ok = addBody({ title: '  Lab   report ', course: 'CHEM', date: '2026-11-26', time: '17:00' })
  assert.equal(ok.body.title, 'Lab report')
  assert.equal(new Date(ok.body.due).getTime(), new Date(2026, 10, 26, 17, 0).getTime())
  assert.match(ok.body.due, /Z$|[+-]\d\d:\d\d$/)
  assert.equal(new Date(addBody({ title: 'x', date: '2026-11-26' }).body.due).getTime(), new Date(2026, 10, 26, 23, 59).getTime())
  assert.ok(addBody({ title: '', date: '2026-11-26' }).error)
  assert.ok(addBody({ title: 'x', date: '' }).error)
  assert.ok(addBody({ title: 'x', date: '2026-02-31' }).error)
  assert.ok(addBody({ title: 'x'.repeat(161), date: '2026-11-26' }).error)
})

test('statusBody and sourceLabel', () => {
  assert.deepEqual(statusBody('done'), { status: 'done' })
  assert.equal(statusBody('deleted'), null)
  assert.equal(sourceLabel('feeds'), 'Calendar feed')
  assert.equal(sourceLabel('zzz'), 'Other')
})
