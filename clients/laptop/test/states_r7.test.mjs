// r7 U5/U6: states kit, offline wording and the approval bar, rendered with worst-case data.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { OFFLINE_ROWS, offlineRow, chainFor, CHAIN, offlineKeyFor } from '../src/lib/health.js'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

async function load(rel, name) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-r7-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  const mod = await import(pathToFileURL(out).href)
  return name ? mod[name] : mod.default
}
const html = (C, props) => renderToStaticMarkup(React.createElement(C, props))

const DENY = /ws:\/\/|token|\.env|config\.json|HUB_HOST|IRIS_|npm|python|localhost|:7865|4401|traceback|taint|quarantine|grant|tool call|argv|scope|Ollama|payload|JSON/i

test('every offline row has a title, one sentence of body and no denylisted term', () => {
  for (const [k, r] of Object.entries(OFFLINE_ROWS)) {
    assert.ok(r.title && r.body, k)
    assert.doesNotMatch(`${r.title} ${r.body} ${r.button || ''}`, DENY, k)
  }
  assert.equal(Object.keys(OFFLINE_ROWS).length, 10)
})

test('the chain has five links in check order and exactly one broken link (none for an account)', () => {
  assert.deepEqual(CHAIN, ['This device', 'Private network', 'Desktop', 'IRIS', 'Thinking'])
  for (const k of Object.keys(OFFLINE_ROWS)) {
    const broken = offlineRow(k).chain.filter((c) => c.state === 'broken')
    assert.equal(broken.length, k === 'account' ? 0 : 1, k)
  }
  const c = chainFor(2)
  assert.deepEqual(c.map((x) => x.state), ['ok', 'ok', 'broken', 'unknown', 'unknown'])
})

test('offline wording fills last seen and reason, and unknown keys fall back to the desktop row', () => {
  assert.match(offlineRow('desktop', { lastSeen: '2 hours ago' }).body, /^Last seen 2 hours ago\./)
  assert.match(offlineRow('safe_mode', { reason: 'a model crash' }).body, /^Because: a model crash\./)
  assert.equal(offlineRow('nonsense').key, 'desktop')
  assert.equal(offlineKeyFor('conn-down', false), 'device')
  assert.equal(offlineKeyFor('conn-down', true), 'desktop')
  assert.equal(offlineKeyFor('conn-auth', true), null)
})

test('OfflineNote names the side that is down and marks the broken link', async () => {
  const OfflineNote = await load('src/views/parts.jsx', 'OfflineNote')
  for (const k of Object.keys(OFFLINE_ROWS)) {
    const out = html(OfflineNote, { kind: k, onAction: () => {} })
    assert.ok(out.includes(OFFLINE_ROWS[k].title.replace(/’/g, '&#x27;').replace(/'/g, '&#x27;')) || out.includes(OFFLINE_ROWS[k].title), k)
    assert.match(out, /Connection path/)
  }
  assert.match(html(OfflineNote, { kind: 'network' }), /Private network \(down\)/)
})

test('ErrorNote: local form hides the raw error under Details; plain form still works', async () => {
  const ErrorNote = await load('src/views/parts.jsx', 'ErrorNote')
  const out = html(ErrorNote, { title: 'Couldn’t load your memory', body: 'Everything else still works.', onRetry: () => {}, details: 'Error: ECONNRESET at 0x0' })
  assert.match(out, /Try again/)
  assert.match(out, /aria-expanded="false"/)
  assert.doesNotMatch(out, /ECONNRESET/, 'raw text is not shown until Details is opened')
  assert.match(html(ErrorNote, { children: 'old style' }), /old style/)
})

test('Skeleton is delayed in CSS (no flash for fast loads) and never exceeds 8 rows', async () => {
  const Skeleton = await load('src/views/parts.jsx', 'Skeleton')
  const out = html(Skeleton, { rows: 50 })
  assert.match(out, /skel-delay/)
  assert.match(out, /aria-busy="true"/)
  assert.equal((out.match(/sheen/g) || []).length, 8)
  const css = fs.readFileSync(path.join(ROOT, 'src/index.css'), 'utf8')
  assert.match(css, /\.skel-delay \{ opacity: 0; animation: fade 160ms ease 300ms forwards; \}/)
})

test('ApprovalBar: 30 pending decisions are one amber line, not 30 cards; hostile text stays inert', async () => {
  const ApprovalBar = await load('src/components/ApprovalBar.jsx')
  const many = Array.from({ length: 30 }, (_, i) => ({ requestId: `r${i}`, reason: `${'A'.repeat(300)} <img src=x onerror=alert(1)>`, command: '{"tool":"send_email"}' }))
  const out = html(ApprovalBar, { confirmations: many, deviceRequests: [] })
  assert.equal((out.match(/data-testid="approval-bar"/g) || []).length, 1)
  assert.match(out, /\(\+29 more\)/)
  assert.match(out, /IRIS is waiting for you:/)
  assert.doesNotMatch(out, /<img/)
  assert.doesNotMatch(out, /send_email/, 'raw tool JSON is not shown on the bar')
  assert.match(out, /Review/)
  assert.equal(html(ApprovalBar, { confirmations: [], deviceRequests: [] }), '')
})

test('the bar carries no Allow/Deny: decisions stay on the approval card', () => {
  const code = fs.readFileSync(path.join(ROOT, 'src/components/ApprovalBar.jsx'), 'utf8').replace(/\/\/.*$/gm, '')
  assert.doesNotMatch(code, /Allow|Deny|confirm_response|respondConfirm|answerConfirm/)
})
