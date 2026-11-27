// Human-voice V-03: the approval card's plain-words line is display-only. The fallback sentence changed; the
// untrusted-content note (taint) still keys off the hub's unchanged `reason` text.
import test from 'node:test'
import assert from 'node:assert/strict'
import { whyLine, untrustedNote } from '../src/lib/approval.js'

test('the default why line is plain and has no question', () => {
  const t = whyLine({})
  assert.equal(t, 'I need your OK for this. Details below.')
  assert.ok(!t.includes('?'))
})

test('untrusted reason text from the hub still raises the amber note', () => {
  assert.match(untrustedNote({ reason: 'web content is in context and this action could be steered by it' }), /outside/i)
  assert.equal(untrustedNote({ reason: 'the user asked' }), '')
})
