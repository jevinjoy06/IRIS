// r7 U11: Today v2 (needs strip, away line, working on, done today with undo, setup rows) incl. worst-case data.
import test from 'node:test'
import assert from 'node:assert/strict'
import { greeting, needsStrip, awayLine, awaySeen, markAwaySeen, workingOn, doneToday, setupRows, sections, NEEDS_STRIP_ROWS } from '../src/lib/today.js'
import { sentenceFor, reversibility } from '../src/lib/approval.js'
import { undoOpen } from '../src/lib/refresh.js'
import { sanitizeForDisplay } from '../src/lib/util.js'

const mem = () => { const m = new Map(); return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)) } }
const opts = { clean: sanitizeForDisplay, sentence: sentenceFor, reversibility }

test('greeting follows the hour and the owner name', () => {
  const at = (h) => new Date(2026, 10, 20, h)
  assert.equal(greeting(at(8)), 'Good morning')
  assert.equal(greeting(at(14), 'Alex'), 'Good afternoon, Alex')
  assert.equal(greeting(at(21), '  '), 'Good evening')
  assert.equal(greeting(at(2)), 'Good evening')
})

test('needs strip: 0, 1, 2 and 99+ decisions; rows capped; count is decisions only', () => {
  assert.equal(needsStrip({}, opts).count, 0)
  const c = (i) => ({ requestId: `r${i}`, reason: `Send file ${i}`, risk: 'outbound' })
  assert.equal(needsStrip({ confirmations: [c(0)] }, opts).label, '1 thing needs you')
  const two = needsStrip({ confirmations: [c(0), c(1)] }, opts)
  assert.equal(two.label, '2 things need you')
  assert.equal(two.more, 0)
  const many = needsStrip({ confirmations: Array.from({ length: 130 }, (_, i) => c(i)), deviceRequests: [{ user_code: 'AB-CD', device_name: 'Phone' }] }, opts)
  assert.equal(many.label, '99+ things need you')
  assert.equal(many.rows.length, NEEDS_STRIP_ROWS)
  assert.equal(many.more, 131 - NEEDS_STRIP_ROWS)
})

test('needs strip: worst-case text is bounded and cleaned, can-not-undo is stated', () => {
  const hostile = { requestId: 'x', reason: 'A'.repeat(400) + '‮<script>alert(1)</script>', risk: 'outbound', command: 'send mail --to=a@b.c' }
  const row = needsStrip({ confirmations: [hostile], deviceRequests: [{ user_code: 'Q', device_name: 'D'.repeat(200) + '\u0007' }] }, opts)
  for (const r of row.rows) {
    assert.ok(r.title.length <= 200, r.title.length)
    assert.doesNotMatch(r.title, /[\u0000-\u001f‮]/)
  }
  assert.equal(row.rows[0].level, 'no')
  assert.equal(row.rows[1].kind, 'device')
})

test('away line: plain counts, nothing when empty, shown once across Today and Ambient', () => {
  assert.equal(awayLine(null), null)
  assert.equal(awayLine({ id: 'd', counts: {}, sections: {} }), null)
  const d = { id: 'dg_1', counts: { did: 2, unsure: 1, approval: 130 } }
  const line = awayLine(d)
  assert.equal(line.id, 'dg_1')
  assert.equal(line.text, 'While you were away: 2 things done, 1 thing IRIS was unsure about, 99+ decisions waiting.')
  assert.equal(awayLine({ id: 'e', sections: { did: [{ text: 'a' }] } }).text, 'While you were away: 1 thing done.')
  const st = mem()
  assert.equal(awaySeen('dg_1', st), false)
  markAwaySeen('dg_1', st) // either surface calls the same helper
  assert.equal(awaySeen('dg_1', st), true)
  assert.equal(awaySeen('dg_2', st), false)
})

test('working on: running tasks only, __turn is not a task, steps capped and mapped', () => {
  const tasks = [
    { id: '__turn', title: 'Working', status: 'running', steps: [] },
    { id: 'a', title: 'Tidy Downloads', status: 'running', steps: [1, 2, 3, 4, 5, 6].map((i) => ({ id: `s${i}`, title: `Step ${i}`, status: i === 6 ? 'running' : 'ok' })) },
    { id: 'b', title: 'Old', status: 'done', steps: [] },
  ]
  const w = workingOn(tasks)
  assert.equal(w.length, 1)
  assert.equal(w[0].steps.length, 4)
  assert.equal(w[0].steps.at(-1).state, 'now')
  assert.deepEqual(workingOn([]), [])
  assert.equal(workingOn(Array.from({ length: 10 }, (_, i) => ({ id: `t${i}`, status: 'running', steps: [] }))).length, 3)
})

test('done today: today only, deduped, Undo only when the hub said so, capped with a count', () => {
  const now = Date.parse('2026-11-20T15:00:00')
  const digest = { sections: { did: [
    { text: 'Moved 12 screenshots', undo: { journal_id: 7, until: '2999-01-01T00:00:00Z' } },
    { text: 'Summarised 9 unread emails', undo: null },
    { text: 'Expired undo', undo: { journal_id: 8, until: '2000-01-01T00:00:00Z' } },
    { text: 'Fetched a page', tainted: true },
  ] } }
  const tasks = [
    { id: 't1', status: 'done', finishedAt: '2026-11-20T09:00:00', summary: 'Opened the lab folder' },
    { id: 't2', status: 'done', finishedAt: '2026-11-19T09:00:00', summary: 'Yesterday' },
    { id: 't3', status: 'failed', finishedAt: '2026-11-20T09:00:00', summary: 'Failed one' },
    { id: 't4', status: 'done', finishedAt: '2026-11-20T10:00:00', summary: 'moved 12 screenshots' },
  ]
  const { rows } = doneToday({ tasks, digest, now }, undoOpen)
  const texts = rows.map((r) => r.text)
  assert.ok(texts.includes('Opened the lab folder'))
  assert.ok(!texts.includes('Yesterday') && !texts.includes('Failed one'))
  assert.equal(texts.filter((t) => /screenshots/i.test(t)).length, 1, 'deduped by text')
  assert.equal(rows.find((r) => /screenshots/i.test(r.text)).undo, null, 'the task row (no undo) wins the dedupe')
  assert.equal(rows.find((r) => r.text === 'Expired undo').undo, null)
  assert.equal(rows.find((r) => r.text === 'Fetched a page').tainted, true)
  const big = doneToday({ tasks: Array.from({ length: 40 }, (_, i) => ({ id: `n${i}`, status: 'done', finishedAt: '2026-11-20T09:00:00', summary: `Thing ${i}` })), now }, undoOpen)
  assert.equal(big.rows.length, 6)
  assert.equal(big.more, 34)
})

test('done today: an open undo from the hub is offered', () => {
  const now = Date.parse('2026-11-20T15:00:00')
  const { rows } = doneToday({ digest: { sections: { did: [{ text: 'Moved files', undo: { journal_id: 7, until: '2999-01-01T00:00:00Z' } }] } }, now }, undoOpen)
  assert.equal(rows[0].undo.journal_id, 7)
})

test('setup rows: one per unfinished item, empty when everything is done', () => {
  const items = [{ id: 'a', title: 'A', body: 'b', done: true }, { id: 'v', title: 'Turn on voice', body: 'x', done: false, action: { id: 'goto', label: 'Open' } }]
  assert.deepEqual(setupRows(items).map((r) => r.id), ['v'])
  assert.deepEqual(setupRows([{ id: 'a', done: true }]), [])
  assert.deepEqual(setupRows(), [])
})

test('0 and 40 events still produce sections without throwing', () => {
  const day = (n) => ({ date: '2026-11-20', sources: { calendar: { status: 'ok', items: Array.from({ length: n }, (_, i) => ({ title: `Event ${i} ${'x'.repeat(60)}`, start: '2026-11-20T09:00:00' })) } } })
  assert.equal(sections(day(0))[0].rows.length, 0)
  assert.equal(sections(day(40))[0].rows.length, 40)
})
