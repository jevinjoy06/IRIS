// UI polish round 4: worst-case data in the Command Center views, and "which thing is offline" wording.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')
const { summarize } = await import(pathToFileURL(path.join(ROOT, 'src/lib/status.js')).href)
const { UNREACHABLE_RE } = await import(pathToFileURL(path.join(ROOT, 'src/lib/health.js')).href)
const { sections } = await import(pathToFileURL(path.join(ROOT, 'src/lib/today.js')).href)

test('status summary says the link is down, not that the hub is "offline"', () => {
  const s = summarize({ connected: false, status: null, models: null })
  assert.equal(s.linkDown, true)
  assert.equal(s.hub, 'Hub unreachable')
  assert.equal(summarize({ connected: true, status: null, models: null }).linkDown, false)
})

test('REST unreachable message is recognised so the note can say what to do', async () => {
  const rest = read('src/lib/rest.js')
  const m = rest.match(/error: '(Could not reach the hub[^']*)'/)
  assert.ok(m && UNREACHABLE_RE.test(m[1]))
})

test('connection-state surfaces use the device/hub wording', () => {
  assert.match(read('src/components/WindowBar.jsx'), /hub unreachable/)
  assert.doesNotMatch(read('src/components/WindowBar.jsx'), /Hub offline/)
  // r7: the sidebar head reads "IRIS · <state>" with a one-line identity ("This PC is your hub" / "Connected to IRIS on ...").
  assert.match(read('src/components/CommandCenter.jsx'), /This PC is your hub/)
  assert.match(read('src/components/CommandCenter.jsx'), /reach your hub/)
  assert.match(read('src/components/StatusStrip.jsx'), /Retry now/)
  assert.match(read('src/components/PairingNotice.jsx'), /Tailscale/)
  assert.match(read('src/views/parts.jsx'), /hubUnreachable/)
})

test('worst-case rows: long unbroken text wraps, empty rows do not render blank', () => {
  for (const f of ['src/views/TasksView.jsx', 'src/views/InboxView.jsx', 'src/views/TodayView.jsx', 'src/components/PairingNotice.jsx', 'src/components/HealthBanner.jsx']) {
    assert.match(read(f), /overflow-wrap:anywhere/, f)
  }
  assert.match(read('src/views/TasksView.jsx'), /Untitled task/)
  assert.match(read('src/views/InboxView.jsx'), /Untitled capture/)
  // Today tolerates missing / non-Latin / huge-count data without throwing.
  const data = { date: '2026-11-20', events: [{ title: '会議'.repeat(80), start: null }, null, {}], deadlines: [], alarms: [] }
  assert.doesNotThrow(() => sections(data))
  assert.doesNotThrow(() => sections(null))
})

test('worst-case Today and Inbox rows render without blanks or raw markup', async () => {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-r4-')), 'b.mjs')
  const React = require('react')
  const { renderToStaticMarkup } = require('react-dom/server')
  await esbuild.build({
    entryPoints: [path.join(ROOT, 'src/views/parts.jsx')], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  const { Empty } = await import(pathToFileURL(out).href)
  const long = 'bartholomew.fitzgerald@northwind-industries-holdings.example.com'
  const h = renderToStaticMarkup(React.createElement(Empty, { title: long, body: long }))
  assert.equal((h.match(/overflow-wrap:anywhere/g) || []).length, 2)
})
