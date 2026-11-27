import { test } from 'node:test'
import assert from 'node:assert/strict'
import { pathToFileURL, fileURLToPath } from 'node:url'
import path from 'node:path'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const { cleanSpoken, pronunciationBody, pronunciationRows, MAX_SPOKEN } = await import(pathToFileURL(path.join(ROOT, 'src/lib/lexicon.js')).href)

test('cleanSpoken strips control characters, folds whitespace and caps length', () => {
  assert.equal(cleanSpoken('bay\u001b[0m   siss\u0000'), 'bay [0m siss')
  assert.equal(cleanSpoken('x'.repeat(200)).length, MAX_SPOKEN)
  assert.equal(cleanSpoken(null), '')
})

test('pronunciationBody validates the written form and sends only written + spoken', () => {
  assert.equal(pronunciationBody('a', 'x').ok, false)
  assert.equal(pronunciationBody('', 'x').ok, false)
  assert.deepEqual(pronunciationBody(' Basys ', 'bay-siss'), { ok: true, body: { written: 'Basys', spoken: 'bay-siss' } })
  assert.deepEqual(pronunciationBody('Basys', '').body, { written: 'Basys', spoken: '' }) // clears
})

test('pronunciationRows tolerates junk and lists spoken entries first', () => {
  const rows = pronunciationRows([null, { written: 'Zed' }, { written: 'Basys', spoken: 'bay-siss', source: 'manual' }, { written: 7 }])
  assert.deepEqual(rows.map((r) => r.written), ['Basys', 'Zed'])
  assert.deepEqual(pronunciationRows(undefined), [])
})
