import { test } from 'node:test'
import assert from 'node:assert/strict'
import { sanitizeText, sanitizeForDisplay, pageSlice, PAGE_SIZE } from '../src/lib/util.js'

test('sanitizeText keeps real text in any script, emoji and smart quotes', () => {
  const s = '日本語の会話 🎌 Привет — it’s “fine”\nnext line\tTab'
  assert.equal(sanitizeText(s), s)
})

test('sanitizeText makes spoofable characters visible', () => {
  assert.equal(sanitizeText('a​b'), 'a\\u{200B}b')
  assert.equal(sanitizeText('x‮y'), 'x\\u{202E}y')
  assert.equal(sanitizeText('\u0007bell'), '\\u{0007}bell')
  assert.equal(sanitizeText('lone\uD800'), 'lone\\u{D800}')
  assert.equal(sanitizeText(null), null)
})

test('the approval-gate sanitizer stays strict ASCII', () => {
  assert.equal(sanitizeForDisplay('é'), '\\u{00E9}')
})

test('pageSlice pages long lists', () => {
  const items = Array.from({ length: 150 }, (_, i) => i)
  const p = pageSlice(items)
  assert.equal(p.shown.length, PAGE_SIZE)
  assert.equal(p.rest, 150 - PAGE_SIZE)
  assert.equal(pageSlice(items, 500).rest, 0)
  assert.deepEqual(pageSlice(undefined), { shown: [], rest: 0 })
})
