// Pocket mode (P07b): layout selection, hold-to-approve state machine, phone approval rules, and the rendered view.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const P = await import(pathToFileURL(path.join(ROOT, 'src/lib/pocket.js')).href)

async function load(rel, exportName = 'default') {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-pocket-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href))[exportName]
}

test('a narrow viewport selects the pocket layout; Electron and wide windows never do', () => {
  assert.equal(P.isPocketLayout({ width: 390, electron: false }), true)
  assert.equal(P.isPocketLayout({ width: P.POCKET_MAX_WIDTH, electron: false }), true)
  assert.equal(P.isPocketLayout({ width: P.POCKET_MAX_WIDTH + 1, electron: false }), false)
  assert.equal(P.isPocketLayout({ width: 390, electron: true }), false)
  for (const bad of [0, -5, NaN, undefined, null]) assert.equal(P.isPocketLayout({ width: bad, electron: false }), false)
})

test('hold-to-approve fires once, only after a full second of continuous holding', () => {
  assert.deepEqual(P.holdState({ pressedAt: null, now: 5000 }), { progress: 0, ready: false, fire: false })
  assert.equal(P.holdState({ pressedAt: 1000, now: 1000 + P.HOLD_MS - 1 }).fire, false)
  const done = P.holdState({ pressedAt: 1000, now: 1000 + P.HOLD_MS })
  assert.equal(done.fire, true)
  assert.equal(done.progress, 1)
  assert.equal(P.holdState({ pressedAt: 1000, now: 9000, fired: true }).fire, false) // never twice
  assert.equal(P.HOLD_MS, 1000)
})

test('always-confirm approvals need a hold; home security is not approvable from a phone', () => {
  assert.equal(P.needsHold({ risk: 'destructive' }), true)
  assert.equal(P.needsHold({ risk: 'outbound' }), true)
  assert.equal(P.needsHold({ domain: 'home_security' }), true)
  assert.equal(P.needsHold({ risk: 'none', domain: 'observe' }), false)
  assert.equal(P.phoneCanApprove({ domain: 'home_security' }), false)
  assert.equal(P.phoneCanApprove({ domain: 'files_user', risk: 'destructive' }), true)
  assert.equal(P.phoneCanApprove(null), false)
})

test('done items: finished tasks only, plain text, capped', () => {
  const tasks = [
    { id: 1, status: 'running', title: 'busy' },
    { id: 2, status: 'done', title: '<b>Backup</b>', summary: 'ok\u0000 done' },
    { id: 3, status: 'failed', title: '', summary: 'x'.repeat(500) },
  ]
  const out = P.doneItems(tasks)
  assert.equal(out.length, 2)
  assert.equal(out[0].title.includes('<'), false)
  assert.equal(out[0].ok, true)
  assert.equal(out[1].title, 'Task')
  assert.equal(out[1].summary.length, 200)
  assert.deepEqual(P.doneItems(null), [])
  assert.equal(P.needsCount({ confirmations: 2, approvals: 1 }), 3)
})

test('HoldButton renders the hold label and a one second hint', async () => {
  const HoldButton = await load('src/views/PocketView.jsx', 'HoldButton')
  const out = renderToStaticMarkup(React.createElement(HoldButton, { label: 'Approve', onConfirm: () => {} }))
  assert.match(out, /data-testid="hold-approve"/)
  assert.match(out, /Hold to approve/)
  assert.match(out, /data-hold-ms="1000"/)
})

test('tabs open on Needs you; App switches layout through isPocketLayout (SSR cannot run the store, so check wiring)', () => {
  assert.deepEqual(P.POCKET_TABS, ['needs', 'done', 'today', 'ask'])
  assert.deepEqual(Object.values(P.TAB_LABEL), ['Needs you', 'Done', 'Today', 'Ask'])
  const view = fs.readFileSync(path.join(ROOT, 'src/views/PocketView.jsx'), 'utf8')
  assert.match(view, /initialTab = 'needs'/)
  const app = fs.readFileSync(path.join(ROOT, 'src/App.jsx'), 'utf8')
  assert.match(app, /isPocketLayout\(\{ width: window\.innerWidth, electron: isElectron \}\)/)
  assert.match(app, /pocket \? <PocketView \/>/)
})
