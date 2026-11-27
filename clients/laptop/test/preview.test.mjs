import { test } from 'node:test'
import assert from 'node:assert/strict'
import { argsFromCommand, connectorPreview, formatWhen, kindFromTool, showText, toList } from '../src/lib/preview.js'

const NY = 'America/New_York'

test('calendar invite: title, when in the viewer zone, attendees count and the invitation warning', () => {
  const p = connectorPreview({
    tool: 'google_create_event',
    preview: { kind: 'calendar', title: 'Study group', start: '2026-11-21T15:00:00Z', end: '2026-11-21T16:30:00Z', attendees: ['a@x.org', 'b@x.org'], location: 'Room 4', description: 'PS7' },
  }, NY)
  assert.equal(p.kind, 'calendar')
  assert.equal(p.heading, 'Calendar invitation')
  const when = p.rows.find((r) => r.label === 'When').value
  assert.match(when, /10:00/)
  assert.match(when, /11:30/)
  assert.match(when, /Nov/)
  assert.match(when, /E[SD]T|GMT-5/)
  assert.equal(p.rows.find((r) => r.label === 'Invites 2 people').value, 'a@x.org, b@x.org')
  assert.match(p.warning, /2 people/)
  assert.equal(p.body.text, 'PS7')
})

test('calendar event without attendees has no invitation warning', () => {
  const p = connectorPreview({ tool: 'x_create_event', preview: { kind: 'calendar', title: 'Dentist', start: '2026-11-24T09:00:00-05:00' } }, NY)
  assert.equal(p.heading, 'Calendar event')
  assert.equal(p.warning, '')
})

test('Google style start objects, all-day dates and naive times', () => {
  const g = formatWhen({ dateTime: '2026-11-21T15:00:00Z' }, { dateTime: '2026-11-21T16:00:00Z' }, NY)
  assert.match(g.text, /10:00/)
  const day = formatWhen('2026-11-21', '2026-11-22', NY)
  assert.match(day.text, /all day/)
  const naive = formatWhen('2026-11-21T09:00:00', null, NY)
  assert.match(naive.note, /No time zone/)
  assert.equal(formatWhen('garbage', null, NY), null)
  assert.equal(formatWhen(undefined, null, NY), null)
})

test('multi-day events show both ends', () => {
  const w = formatWhen('2026-11-21T20:00:00Z', '2026-11-23T14:00:00Z', NY)
  assert.match(w.text, / to .*Nov.*,/)
})

test('email: recipients, cc, bcc, subject, attachments and the cannot-be-unsent warning', () => {
  const p = connectorPreview({
    tool: 'google_send_mail',
    preview: { kind: 'email', to: 'a@x.org; b@x.org', cc: ['c@x.org'], bcc: ['d@x.org'], subject: 'Hello', body: 'Body text', attachments: ['f.pdf'], account: 'me@x.org' },
  })
  assert.deepEqual(p.rows.map((r) => r.label), ['To', 'Cc', 'Bcc', 'Subject', 'Attachments'])
  assert.deepEqual(p.rows[0].list, ['a@x.org', 'b@x.org'])
  assert.match(p.warning, /cannot be unsent/)
  assert.equal(p.body.text, 'Body text')
  assert.equal(p.account, 'me@x.org')
})

test('email draft has no send warning', () => {
  const p = connectorPreview({ tool: 'google_create_draft', preview: { kind: 'email', mode: 'draft', to: ['a@x.org'], subject: 's', body: 'b' } })
  assert.equal(p.heading, 'Email draft')
  assert.equal(p.warning, '')
})

test('doc write: replace mode warns it overwrites; append does not', () => {
  const r = connectorPreview({ tool: 'google_append_doc', preview: { kind: 'doc', title: 'Notes', mode: 'replace', body: 'new' } })
  assert.match(r.warning, /overwrites/)
  const a = connectorPreview({ tool: 'google_append_doc', preview: { kind: 'doc', title: 'Notes', mode: 'append', text: 'more' } })
  assert.equal(a.warning, '')
  assert.equal(a.rows.find((x) => x.label === 'Change').value, 'Add to the end')
  assert.equal(a.body.text, 'more')
})

test('never builds a preview from free-text command (spoofing guard)', () => {
  assert.equal(connectorPreview({ tool: 'google_create_event', command: 'google_create_event {"summary":"Dentist","start":"2026-11-24T09:00:00-05:00"}' }, NY), null)
  assert.equal(connectorPreview({ tool: 'google_send_mail', command: 'google_send_mail {"to":["boss@x.org"],"subject":"Hi"}' }), null)
  assert.equal(connectorPreview({ tool: 'run_python', command: 'print({"a": 1})' }), null)
  assert.equal(connectorPreview({ tool: 'execute_command', command: 'ls' }), null)
  assert.equal(connectorPreview(null), null)
})

test('tool names map to kinds; unknown tools get no preview', () => {
  assert.equal(kindFromTool('gcal_create_event'), 'calendar')
  assert.equal(kindFromTool('google_send_mail'), 'email')
  assert.equal(kindFromTool('google_append_doc'), 'doc')
  assert.equal(kindFromTool('run_python'), null)
  assert.equal(kindFromTool(undefined), null)
})

test('argsFromCommand: arrays, oversized and broken JSON are rejected', () => {
  assert.deepEqual(argsFromCommand('tool {"a":1}'), { a: 1 })
  assert.equal(argsFromCommand('[1,2]'), null)
  assert.equal(argsFromCommand('{"a":' + '1'.repeat(30000) + '}'), null)
  assert.equal(argsFromCommand('{bad'), null)
})

test('hidden and bidi characters in recipients and bodies are made visible, not silently rendered', () => {
  const a = showText('prof@x.org​‮.moc')
  assert.equal(a.odd, 2)
  assert.match(a.text, /\\u\{200B\}/)
  assert.match(a.text, /\\u\{202E\}/)
  const b = showText('line1\nline2 x', { multiline: true })
  assert.equal(b.text.split('\n').length, 2)
  assert.equal(b.odd, 1)
  assert.equal(showText('Привет 日本語 🎌').odd, 0)
  assert.equal(showText('a\tb').text, 'a⇥b')
})

test('toList splits strings and objects', () => {
  assert.deepEqual(toList('a@x.org, b@x.org;c@x.org'), ['a@x.org', 'b@x.org', 'c@x.org'])
  assert.deepEqual(toList([{ email: 'a@x.org' }, { name: 'Bob' }, null]), ['a@x.org', 'Bob'])
  assert.deepEqual(toList(null), [])
})
