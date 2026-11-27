// R2-18 T2: Today formatting. A failed or hung source only blanks its own section.
import test from 'node:test'
import assert from 'node:assert/strict'
import { timeLabel, rowOf, sections, visible, summary, anyFailed, shouldDefaultToToday, onboardingDone } from '../src/lib/today.js'

const DAY = {
  date: '2026-11-20',
  sources: {
    calendar: { status: 'ok', items: [{ title: 'Chem lecture', start: '2026-11-20T09:30:00-06:00', end: '2026-11-20T10:45:00-06:00', all_day: false }, { title: 'Fall break', start: '2026-11-20', all_day: true }] },
    assignments: { status: 'ok', items: [{ id: 1, title: 'Lab report', course: 'CHEM', due: '2026-11-19T23:00:00-06:00' }] },
    mail: { status: 'unavailable', items: [] },
    captures: { status: 'ok', items: [] },
    alarms: { status: 'timeout', items: [] },
    weird_new: { status: 'ok', items: [{ title: 'x' }] },
  },
}

test('timeLabel keeps the hub wall clock', () => {
  assert.equal(timeLabel('2026-11-20T09:30:00-06:00'), '09:30')
  assert.equal(timeLabel('2026-11-20', true), 'All day')
  assert.equal(timeLabel('nope'), '')
})

test('sections follow the fixed order and append unknown sources', () => {
  assert.deepEqual(sections(DAY).map((s) => s.id), ['calendar', 'assignments', 'mail', 'captures', 'alarms', 'weird_new'])
})

test('calendar rows carry time ranges and all-day', () => {
  const cal = sections(DAY)[0]
  assert.equal(cal.rows[0].secondary, '09:30 to 10:45')
  assert.equal(cal.rows[1].secondary, 'All day')
})

test('assignments past due are labelled overdue', () => {
  assert.equal(sections(DAY)[1].rows[0].secondary, 'CHEM, overdue')
})

test('a timed-out source shows a note, an unavailable one stays out of the way, an empty ok one is hidden', () => {
  const by = Object.fromEntries(sections(DAY).map((s) => [s.id, s]))
  assert.equal(by.alarms.note, 'Took too long to load')
  assert.equal(visible(by.alarms), true)
  assert.equal(visible(by.mail), false)
  assert.equal(visible(by.captures), false)
  assert.equal(anyFailed(DAY), true)
})

test('summary counts what is on', () => {
  assert.equal(summary(DAY), '2 events, 1 due')
  assert.equal(summary({ sources: {} }), '')
})

test('junk never throws', () => {
  for (const bad of [null, undefined, 5, 'x', {}, { sources: null }, { sources: { calendar: null, mail: { status: 'ok', items: 'no' }, c: { status: 'ok', items: [null, 4, {}, { title: '<b>a</b>' }] } } }]) {
    assert.ok(Array.isArray(sections(bad)))
    summary(bad)
  }
  assert.doesNotMatch(rowOf('c', { title: '<img src=x>' }, '').primary, /[<>]/)
})

test('default view switches to Today only after first-run is done and only from the untouched default', () => {
  assert.equal(shouldDefaultToToday('tasks', '1'), true)
  assert.equal(shouldDefaultToToday('tasks', null), false)
  assert.equal(shouldDefaultToToday('memory', '1'), false)
  assert.equal(onboardingDone({ getItem: () => '1' }), true)
  assert.equal(onboardingDone({ getItem: () => { throw new Error('denied') } }), false)
})
