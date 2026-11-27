import test from 'node:test'
import assert from 'node:assert/strict'
import { kindOf, factsFor, sentenceFor, verbLabel, reversibility, whyLine, untrustedNote, isBatchable, parseFlags, KIND_LINE, VERB_LABEL } from '../src/lib/approval.js'

const mail = { tool: 'send_email', risk: 'outbound', command: 'send_email --to priya.nair@example.com --subject "Q3 budget" --attach Q3_Budget_v4.xlsx', targetDevice: 'desktop' }

test('kind and verb label per tool', () => {
  const cases = [
    ['send_email', 'email', 'Send it'], ['file_delete', 'delete', 'Delete it'], ['file_move', 'move', 'Move them'],
    ['file_write', 'write', 'Save it'], ['run_python', 'command', 'Run it'], ['execute_command', 'command', 'Run it'],
    ['mcp__x__y', 'connector', 'Go ahead'], ['whatever', 'other', 'Go ahead'], ['home_unlock', 'home', 'Do it'],
  ]
  for (const [tool, kind, verb] of cases) {
    assert.equal(kindOf({ tool }), kind, tool)
    assert.equal(verbLabel({ tool }), verb, tool)
    assert.ok(KIND_LINE[kind] && VERB_LABEL[kind])
  }
  assert.equal(kindOf({ risk: 'spend' }), 'spend')
  for (const v of Object.values(VERB_LABEL)) assert.doesNotMatch(v, /^(OK|Submit|Allow once)$/)
})

test('email facts: To, Subject, Attaches; sentence is verb + object', () => {
  assert.deepEqual(factsFor(mail), [['To', 'priya.nair@example.com'], ['Subject', 'Q3 budget'], ['Attaches', 'Q3_Budget_v4.xlsx']])
  assert.equal(sentenceFor(mail), 'Send a message to priya.nair@example.com about "Q3 budget".')
})

test('file facts read the path from the summary and never invent', () => {
  const c = { tool: 'file_write', command: 'write file C:\\Users\\demo\\Documents\\notes.txt\nContent:\nhi', targetDevice: 'laptop' }
  const f = Object.fromEntries(factsFor(c))
  assert.equal(f.File, 'notes.txt')
  assert.equal(f.Where, 'C:\\Users\\demo\\Documents')
  assert.deepEqual(factsFor({ tool: 'mystery', command: 'do it' }), [])
})

test('reversibility fails closed: only an explicit hub claim says Can undo', () => {
  assert.equal(reversibility({ tool: 'file_move' }).level, 'unknown')
  assert.equal(reversibility({ tool: 'file_move', undoable: true }).label, 'Can undo')
  assert.equal(reversibility({ tool: 'file_move', undoable: true, undoHours: 24 }).label, 'Can undo for 24 hours')
  assert.equal(reversibility({ tool: 'file_delete', risk: 'destructive' }).label, 'Can’t undo')
  assert.equal(reversibility(mail).level, 'no')
  assert.equal(reversibility({ tool: 'run_python' }).level, 'unknown')
  assert.equal(reversibility({ undoable: 'yes' }).level, 'unknown')
})

test('always-confirm and risky calls are never batchable', () => {
  assert.equal(isBatchable({ foreverGated: true, risk: 'none' }), false)
  for (const risk of ['destructive', 'outbound', 'spend']) assert.equal(isBatchable({ risk }), false)
  assert.equal(isBatchable({ risk: null }), true)
  assert.match(whyLine({ foreverGated: true }), /always asks/i)
  assert.match(whyLine(mail), /sends anything as you/)
})

test('untrusted note appears only for outside content', () => {
  assert.match(untrustedNote({ reason: 'web/file content is in context and this action could be steered by it' }), /outside/)
  assert.equal(untrustedNote({ reason: 'This sends an email as you.' }), '')
})

test('worst case lengths: 300-char subject and 40-char unbroken names keep full text in facts', () => {
  const long = 'S'.repeat(300)
  const c = { tool: 'send_email', command: `send_email --to ${'a'.repeat(40)}@example.com --subject "${long}"` }
  assert.equal(Object.fromEntries(factsFor(c)).Subject, long)
  assert.equal(parseFlags('t --k "a b" --z q').k, 'a b')
  assert.doesNotThrow(() => factsFor({}))
  assert.doesNotThrow(() => sentenceFor({}))
})

import { toolTitle } from '../src/lib/approval.js'
import { humanDuration } from '../src/lib/util.js'

test('approval headlines are plain language; unknown tools get a generic line, never the raw id (b10 finding 6)', () => {
  assert.equal(toolTitle('execute_command'), 'Run a command')
  assert.equal(toolTitle('file_delete'), 'Delete files')
  assert.equal(toolTitle('mail_send'), 'Send an email')
  for (const t of ['frobnicate_widget', 'mcp__srv__do_thing', '', undefined, null, '__proto__', 'constructor']) {
    const s = toolTitle(t)
    assert.ok(s && !/_/.test(s) && s.toLowerCase() !== String(t ?? '').toLowerCase(), `${t} -> ${s}`)
  }
  assert.equal(toolTitle('mcp__srv__do_thing'), 'Use a connected service')
  assert.equal(toolTitle('frobnicate_widget'), 'Do something')
})

test('the approval list shows the plain title and keeps the raw id and hash behind Details', async () => {
  const fs = await import('node:fs')
  const R = await import('../src/lib/refresh.js')
  const v = R.approvalView({ id: 'a', tool: 'execute_command', args: {}, args_hash: 'f'.repeat(64) })
  assert.equal(v.title, 'Run a command')
  assert.equal(v.tool, 'execute_command', 'the raw id stays available')
  const parts = fs.readFileSync(new URL('../src/views/autonomyParts.jsx', import.meta.url), 'utf8')
  assert.match(parts, /<details open=\{open \|\| v\.needsTyping\}/, 'typed-confirm approvals show the facts open')
  assert.match(parts, /<summary[^>]*>Details<\/summary>/)
  for (const f of ['ApprovalsSection', 'PocketView']) {
    const src = fs.readFileSync(new URL(`../src/views/${f}.jsx`, import.meta.url), 'utf8')
    assert.doesNotMatch(src, /Frozen hash/, `${f}: the hash lives in ApprovalDetails only`)
    assert.doesNotMatch(src, /\{v\.tool\}/, `${f}: no raw tool id as a headline`)
    assert.match(src, /<ApprovalDetails/)
  }
})

test('undo hours read as days or weeks when long', () => {
  assert.equal(reversibility({ undoable: true, undoHours: 167 }).label, 'Can undo for 6 days')
  assert.equal(reversibility({ undoable: true, undoHours: 24 }).label, 'Can undo for 24 hours')
  assert.equal(humanDuration(30 * 24 * 3600000), '4 weeks')
})
