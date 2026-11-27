import test from 'node:test'
import assert from 'node:assert/strict'
import { groupDrafts, selectedIds, reviewBody, fmtMinutes, factsByField, lectureRows } from '../src/lib/study.js'

test('groupDrafts groups by deck, tolerating junk', () => {
  const g = groupDrafts([{ id: 1, deck: 'bio' }, { id: 2, deck: 'chem' }, { id: 3, deck: 'bio' }, { id: 4 }])
  assert.deepEqual(g.map((x) => [x.deck, x.cards.length]), [['bio', 2], ['chem', 1], ['default', 1]])
  assert.deepEqual(groupDrafts(null), [])
})

test('selectedIds drops stale ids and non-integers', () => {
  assert.deepEqual(selectedIds([{ id: 1 }, { id: 2 }, { id: 'x' }], new Set([2, 9, 'x'])), [2])
  assert.deepEqual(selectedIds([{ id: 1 }], [1]), [1])
})

test('reviewBody needs a valid action and ids', () => {
  assert.deepEqual(reviewBody('approve', [1]), { action: 'approve', ids: [1] })
  assert.equal(reviewBody('approve', []), null)
  assert.equal(reviewBody('nuke', [1]), null)
})

test('fmtMinutes', () => {
  assert.equal(fmtMinutes(0), '0 min')
  assert.equal(fmtMinutes(45), '45 min')
  assert.equal(fmtMinutes(120), '2 h')
  assert.equal(fmtMinutes(135), '2 h 15 min')
  assert.equal(fmtMinutes('x'), '0 min')
})

test('factsByField groups values', () => {
  assert.deepEqual(factsByField([{ field: 'exam', value: 'May 5' }, { field: 'exam', value: 'May 9' }, { field: 'prof', value: 'Lee' }, {}]),
    [{ field: 'exam', values: ['May 5', 'May 9'] }, { field: 'prof', values: ['Lee'] }])
})

test('lectureRows: newest first, capped, tolerant of junk', () => {
  assert.deepEqual(lectureRows({}), [])
  assert.deepEqual(lectureRows({ lectures: 'x' }), [])
  const rows = lectureRows({ lectures: [{ title: 'A', date: '2026-11-01T10:00', lines: 3 }, null, { title: 'B', date: '2026-11-12', lines: 'x' }] })
  assert.deepEqual(rows, [{ title: 'B', date: '2026-11-12', lines: 0 }, { title: 'A', date: '2026-11-01', lines: 3 }])
  assert.equal(lectureRows({ lectures: Array.from({ length: 30 }, (_, i) => ({ title: 't' + i })) }).length, 10)
})
