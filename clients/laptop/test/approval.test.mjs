import { test } from 'node:test'
import assert from 'node:assert/strict'
import { escapeCommand, describeCommand, scrolledToEnd, canApprove, LONG_CHARS } from '../src/lib/approval.js'

test('plain printable command passes through unchanged', () => {
  const c = 'send_email --to a@b.com --subject "Q3"'
  assert.equal(escapeCommand(c), c)
  const d = describeCommand(c)
  assert.equal(d.long, false)
  assert.equal(d.odd, 0)
})

test('newlines, tabs, CR and long space runs become visible markers', () => {
  assert.equal(escapeCommand('a\nb'), 'a⏎\nb')
  assert.equal(escapeCommand('a\tb'), 'a⇥b')
  assert.equal(escapeCommand('a\rb'), 'a␍b')
  assert.equal(escapeCommand('a' + ' '.repeat(200) + 'b'), 'a␣×200b')
  assert.equal(escapeCommand('a  b'), 'a  b') // short runs stay readable
})

test('zero-width, bidi, NBSP and non-ASCII characters are escaped, never silent', () => {
  assert.equal(escapeCommand('x​y'), 'x\\u{200B}y')
  assert.equal(escapeCommand('old‮reports'), 'old\\u{202E}reports')
  assert.equal(escapeCommand('a b'), 'a\\u{00A0}b')
  assert.equal(escapeCommand('\u{1F600}'), '\\u{1F600}')
  assert.ok(describeCommand('x​y').odd === 1)
})

test('the 200-blank-lines-then-rm trick is long, counted, and the tail stays in the text', () => {
  const cmd = 'ls\n'.concat('\n'.repeat(200), '; rm -rf ~')
  const d = describeCommand(cmd)
  assert.equal(d.long, true)
  assert.equal(d.lines, 202)
  assert.ok(d.text.endsWith('; rm -rf ~'))
  assert.ok(describeCommand('a'.repeat(LONG_CHARS + 1)).long)
})

test('approval is gated until the whole command has been shown; deny is not part of the gate', () => {
  assert.equal(canApprove({ overflowing: false, expanded: false, atEnd: false }), true)
  assert.equal(canApprove({ overflowing: true, expanded: false, atEnd: false }), false)
  assert.equal(canApprove({ overflowing: true, expanded: true, atEnd: false }), true)
  assert.equal(canApprove({ overflowing: true, expanded: false, atEnd: true }), true)
  assert.equal(scrolledToEnd({ scrollTop: 100, clientHeight: 100, scrollHeight: 300 }), false)
  assert.equal(scrolledToEnd({ scrollTop: 199, clientHeight: 100, scrollHeight: 300 }), true)
})
