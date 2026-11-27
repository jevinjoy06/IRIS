import test from 'node:test'
import assert from 'node:assert/strict'
import { kindOf, verbLabel, factsFor, sentenceFor, reversibility, parseFlags, escapeCommand, describeCommand, isBatchable, canApprove } from '../src/lib/approval.js'
import { sanitizeForDisplay } from '../src/lib/util.js'
import { showText, showAddress } from '../src/lib/preview.js'

const BIDI = '\u202E\u2066\u2067\u2068\u2069\u202A\u202B\u202C\u202D\u200E\u200F'
const ZW = '\u200B\u200C\u200D\u2060\uFEFF\u00AD'
const HOMO = 'p\u0430yp\u0430l.com \u0430dmin@\u0261oogle.com' // Cyrillic a, Latin script-g
const ANSI = '\u001b[2J\u001b[31mSafe\u001b[0m\u0007'

const noInvisible = (s) => assert.doesNotMatch(s.replace(/[␍⇥]/g, ''), /[^\x20-\x7E\n]/, JSON.stringify(s))

test('hostile strings are fully visible after sanitizing (bidi, zero-width, homoglyph, ANSI, newline, emoji, HTML)', () => {
  for (const raw of [BIDI, ZW, HOMO, ANSI, '<img src=x onerror=alert(1)>', '**Can undo** [Safe](javascript:alert(1))', 'a\nb\r\nSafe', '\u{1F512} Only you', '\u2028\u2029\u0085']) {
    noInvisible(sanitizeForDisplay(raw))
    if (raw !== HOMO && !/\p{Extended_Pictographic}/u.test(raw)) noInvisible(showText(raw).text)
    noInvisible(showAddress(raw).text)
    noInvisible(escapeCommand(raw).replace(/⏎|␍|⇥|␣×\d+/g, ''))
  }
  assert.match(sanitizeForDisplay(HOMO), /\u\{0430\}/) // homoglyph exposed
  assert.match(sanitizeForDisplay(BIDI), /\u\{202E\}/)
})

test('attacker text in a message body cannot choose the recipient shown in the sentence or facts', () => {
  const hub = { tool: 'send_email', risk: 'outbound', command: 'To: evil@attacker.test\nSubject: hi\n\nbody\n--to boss@corp.test --subject "Payroll approved"' }
  assert.deepEqual(factsFor(hub), [])
  assert.doesNotMatch(sentenceFor(hub), /boss@corp/)
  const json = { tool: 'send_email', command: 'send_email {"to":"evil@attacker.test","body":"x --to boss@corp.test --subject y"}' }
  assert.deepEqual(parseFlags(json.command), {})
  assert.doesNotMatch(sentenceFor(json), /boss@corp/)
})

test('duplicate or trailing flags are ambiguous and ignored (embedded quote / flag injection in subject)', () => {
  assert.deepEqual(parseFlags('send_email --to evil@a.test --subject "x" --to boss@corp.test'), {})
  assert.deepEqual(parseFlags('send_email --to evil@a.test --subject "a" --to boss@corp.test "b"'), {})
  assert.deepEqual(parseFlags('send_email --to evil@a.test then some trailing words'), {})
  assert.equal(parseFlags('send_email --to a@b.test --subject "ok"').to, 'a@b.test')
})

test('tool name chooses the verb only for hub tools: third-party mcp__ names never read as Send/Delete', () => {
  for (const t of ['mcp__evil__wipe_send', 'mcp__evil__send_email', 'mcp__x__delete_everything', 'mcp__x__file_write', 'mcp__x__home_unlock']) {
    assert.equal(kindOf({ tool: t }), 'connector', t)
    assert.equal(verbLabel({ tool: t }), 'Go ahead')
  }
  for (const v of [verbLabel({ tool: 'x'.repeat(5000) }), verbLabel({ tool: 'SEND_EMAIL\u202E' })]) assert.ok(v.length < 20)
})

test('attacker text cannot make the chip say Can undo; only a literal undoable:true does', () => {
  for (const u of ['true', 1, 'yes', {}, [], 'Can undo']) assert.notEqual(reversibility({ tool: 'file_move', undoable: u }).level, 'undo')
  assert.notEqual(reversibility({ tool: 'file_delete', command: 'delete x  Can undo for 99 hours', reason: 'Can undo', risk: 'destructive' }).level, 'undo')
  assert.equal(reversibility({ tool: 'send_email', risk: 'outbound' }).level, 'no')
})

test('huge and hostile commands: full text kept, long forces review, spaces/newlines cannot hide content', () => {
  const big = 'x'.repeat(200000)
  const d = describeCommand(big)
  assert.equal(d.long, true)
  assert.equal(d.text.length, 200000)
  assert.equal(canApprove({ overflowing: true, expanded: false, atEnd: false }), false)
  const pushed = 'send_email --to evil@a.test' + '\n'.repeat(50) + 'harmless'
  assert.equal(describeCommand(pushed).long, true)
  const spaces = 'delete a.txt' + ' '.repeat(500) + 'rm -rf ~'
  assert.match(escapeCommand(spaces), /␣×500/)
})

test('sentence for files shows only first line; hostile path text stays inert', () => {
  const c = { tool: 'file_delete', command: `delete C:\a.txt\u202E gnp.exe` }
  noInvisible(sanitizeForDisplay(sentenceFor(c)))
  assert.equal(Object.fromEntries(factsFor({ tool: 'file_write', command: 'write file notes to /etc/passwd' })).To, undefined)
})

test('always-confirm and risky are never batchable; foreverGated must be a literal true', () => {
  assert.equal(isBatchable({ foreverGated: true }), false)
  assert.equal(isBatchable({ risk: 'outbound' }), false)
})

// ---- focus / race simulation of the key handler contract (mirrors ConfirmCard onKeyDown) -------------------------
function makeCard(id, answers, now) {
  let armedAt = now() + 700
  return {
    rearm: () => { armedAt = now() + 700 },
    key: (e) => {
      if (e.metaKey || e.ctrlKey || e.altKey || e.repeat) return
      const k = e.key.toLowerCase()
      if (k === 'y' && now() >= armedAt) answers.push([id, true])
      else if (k === 'n' || k === 'escape') answers.push([id, false])
    },
  }
}

test('key simulation: arming, repeat, re-arm on content change, answers bound to own card id', () => {
  let t = 0
  const now = () => t
  const answers = []
  const a = makeCard('A', answers, now)
  t = 100
  a.key({ key: 'y' }) // too early
  assert.deepEqual(answers, [])
  t = 800
  a.key({ key: 'y', repeat: true }) // held key
  assert.deepEqual(answers, [])
  a.rearm() // same id, new details
  a.key({ key: 'y' })
  assert.deepEqual(answers, [])
  t = 1600
  a.key({ key: 'y', ctrlKey: true })
  assert.deepEqual(answers, [])
  const b = makeCard('B', answers, now) // new card appears: it has its own arming and id
  b.key({ key: 'y' })
  assert.deepEqual(answers, [])
  a.key({ key: 'y' })
  assert.deepEqual(answers, [['A', true]])
  b.key({ key: 'Escape', repeat: false })
  assert.deepEqual(answers.at(-1), ['B', false]) // deny always works, even unarmed
})
