import test from 'node:test'
import assert from 'node:assert/strict'
import { num, compactCount, plural, asFactList } from '../src/lib/format.mjs'

test('num: a missing or garbage reading is a dash, never 0.0 or NaN', () => {
  for (const v of [null, undefined, '', NaN, Infinity, 'abc', {}]) assert.equal(num(v), '—')
  assert.equal(num(12.345), '12.3')
  assert.equal(num('7', 0), '7')
  assert.equal(num(0), '0.0')
})

test('compactCount: huge, zero, negative, non-numeric', () => {
  assert.equal(compactCount(0), '0')
  assert.equal(compactCount(999), '999')
  assert.equal(compactCount(1234), '1.2k')
  assert.equal(compactCount(1_000_000), '1M')
  assert.equal(compactCount(250_000_000), '250M')
  assert.equal(compactCount(9e15), '9000T')
  assert.equal(compactCount(-2500), '-2.5k')
  assert.equal(compactCount(null), '—')
  assert.equal(compactCount('x'), '—')
})

test('plural', () => {
  assert.equal(plural(0, 'client'), '0 clients')
  assert.equal(plural(1, 'client'), '1 client')
  assert.equal(plural(12345, 'client'), '12.3k clients')
})

test('asFactList rejects error bodies (used to crash .filter) and repairs odd rows', () => {
  assert.throws(() => asFactList({ detail: 'Not authenticated' }), /not return a list/)
  assert.throws(() => asFactList(null))
  assert.deepEqual(asFactList([]), [])
  const rows = asFactList([null, 5, { id: 1, tier: 'weird', content: null }, { id: 2, tier: 'core', content: '日本語のメモ 🧠', importance: 9 }])
  assert.equal(rows.length, 2)
  assert.equal(rows[0].tier, 'archive')
  assert.equal(rows[0].content, '')
  assert.equal(rows[1].content, '日本語のメモ 🧠')
})
