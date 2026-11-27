// V1-13 / SP-05 / R4-05b: Help pages, diagnostics request, client log, status dot (pure logic; no React, no network).
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseMarkdown, parseInline, topicsFromFiles, searchTopics } from '../src/lib/help.js'
import { requestDiagnostics } from '../src/lib/diagnostics.js'
import { record, clientLogText, clearClientLog, installClientLog } from '../src/lib/clientLog.js'
import { dotState, checkSummary, DOT } from '../src/lib/healthDot.js'
import { checkHelp } from '../tools/build-help.mjs'

const helpDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'help')

test('bundled help pages are valid, titled, offline and have no jargon in prose', () => {
  const { files, problems } = checkHelp(helpDir)
  assert.deepEqual(problems, [])
  assert.ok(files.length >= 5)
})

test('markdown: headings, lists, inline, links only as data (never HTML)', () => {
  const b = parseMarkdown('# T\n\nHello **bold** and `code`.\n\n- a\n- b\n\n1. one\n2. two\n\n<script>alert(1)</script>')
  assert.deepEqual(b.map((x) => x.t), ['h', 'p', 'ul', 'ol', 'p'])
  assert.equal(b[2].items.length, 2)
  const last = b.at(-1).inline.map((n) => n.t)
  assert.deepEqual(last, ['text'])                         // raw HTML stays text; the view renders text nodes only
  assert.deepEqual(parseInline('[x](https://a.example/p)')[0], { t: 'a', v: 'x', href: 'https://a.example/p' })
  assert.deepEqual(parseInline('[x](javascript:alert(1))').map((n) => n.t), ['text'])   // only http(s) links
})

test('topics are ordered by file name, titled by the first heading and searchable', () => {
  const t = topicsFromFiles({ '../../help/02-b.md': '# Beta\n\nsecond', '../../help/01-a.md': '# Alpha\n\nabout apples' })
  assert.deepEqual(t.map((x) => x.id), ['a', 'b'])
  assert.equal(t[0].title, 'Alpha')
  assert.deepEqual(searchTopics(t, 'APPLES').map((x) => x.id), ['a'])
  assert.equal(searchTopics(t, '').length, 2)
})

function fakeFetch(status, { headers = {} } = {}) {
  const calls = []
  const fn = async (url, init) => {
    calls.push({ url, init })
    return { ok: status >= 200 && status < 300, status, headers: { get: (k) => headers[k.toLowerCase()] }, blob: async () => ({ size: 3 }) }
  }
  fn.calls = calls
  return fn
}

test('diagnostics: posts the client log with auth and returns the zip name', async () => {
  const f = fakeFetch(200, { headers: { 'content-disposition': 'attachment; filename="iris-report-1.zip"' } })
  const r = await requestDiagnostics({ fetchFn: f, base: 'http://h', headers: { Authorization: 'x' }, clientLog: 'line' })
  assert.equal(r.ok, true)
  assert.equal(r.filename, 'iris-report-1.zip')
  assert.equal(f.calls[0].url, 'http://h/api/log/diagnostics')
  assert.equal(JSON.parse(f.calls[0].init.body).client_log, 'line')
  assert.equal(f.calls[0].init.headers.Authorization, 'x')
})

test('diagnostics: every failure is plain language with no status numbers or addresses', async () => {
  for (const s of [401, 403, 404, 500]) {
    const r = await requestDiagnostics({ fetchFn: fakeFetch(s), base: 'http://10.0.0.5:7865' })
    assert.equal(r.ok, false)
    assert.doesNotMatch(r.error, /\d{3}|http|10\.0|token|api/i, r.error)
  }
  const down = await requestDiagnostics({ fetchFn: async () => { throw new TypeError('fetch failed') }, base: 'http://x' })
  assert.match(down.error, /could not reach the hub/i)
})

test('client log keeps the last lines, one per record, and captures errors and console output', () => {
  clearClientLog()
  for (let i = 0; i < 350; i++) record('warn', `n${i}`)
  const text = clientLogText().split('\n')
  assert.equal(text.length, 300)
  assert.match(text.at(-1), /warn n349$/)
  const handlers = {}
  const seen = []
  const con = { warn: (...a) => seen.push(a), error: () => {} }
  installClientLog({ addEventListener: (ev, fn) => { handlers[ev] = fn } }, con)
  handlers.error({ message: 'boom' })
  handlers.unhandledrejection({ reason: new Error('nope') })
  con.warn('careful', { a: 1 })
  const t = clientLogText()
  assert.match(t, /uncaught boom/)
  assert.match(t, /unhandled Error: nope/)
  assert.match(t, /careful \{"a":1\}/)
  assert.equal(seen.length, 1)                               // the original console still ran
})

test('status dot: red, yellow, green, grey, each with its own words', () => {
  const block = { level: 'block', title: 'A', body: 'b', hint: 'npm run x' }
  const warn = { level: 'warn', title: 'W', body: 'w' }
  const info = { level: 'info', title: 'I', body: 'i' }
  assert.equal(dotState({ connected: true, issues: [] }), DOT.ok)
  assert.equal(dotState({ connected: true, issues: [info] }), DOT.ok)
  assert.equal(dotState({ connected: true, issues: [warn] }), DOT.attention)
  assert.equal(dotState({ connected: true, issues: [warn, block] }), DOT.problem)
  assert.equal(dotState({ connected: false, issues: [block] }), DOT.offline)
  assert.equal(dotState({ connected: false, issues: [] }), DOT.offline)
  assert.equal(new Set(Object.values(DOT).map((d) => d.label)).size, 4)   // never colour alone: each state has a unique word
})

test('Check IRIS summary shows titles and bodies, never the technical hint', () => {
  const s = checkSummary([{ level: 'block', title: 'T', body: 'B', hint: 'python scripts/x.py' }, { level: 'info', title: 'i', body: 'i' }])
  assert.equal(s.ok, false)
  assert.deepEqual(s.lines, [{ title: 'T', body: 'B' }])
  assert.deepEqual(checkSummary([]), { ok: true, lines: [] })
  assert.ok(fs.existsSync(helpDir))
})
