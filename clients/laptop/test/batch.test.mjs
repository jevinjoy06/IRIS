// Batch approval cards (R2-03 M2 / R2-05 A2) and the Health view's formatting. Pure logic plus a static render of the
// card with the store stubbed out (effects do not run in server rendering; the tick/answer flow is covered by the pure
// helpers and by the hub tests, which prove an unticked row is never sent).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { allowLabel, batchPreview, tickedIds, toggled } from '../src/lib/batch.js'
import { batteryTone, freeTone, healthRows, trendText } from '../src/lib/machineHealth.js'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

const mail = (extra = {}) => ({
  tool: 'mail_batch_send',
  preview: {
    verified: true, kind: 'mail_batch', action: 'send',
    rows: [
      { id: 'a1', hash: 'f'.repeat(64), to: ['prof@x.org'], cc: [], subject: 'Re: Lab', body: 'Thanks.\nSee you.', kind: 'reply', provider: 'gmail', verified: true },
      { id: 'b2', hash: 'e'.repeat(64), to: ['ta@x.org'], cc: ['c@x.org'], subject: 'Question', body: 'Hi', kind: 'new', provider: 'gmail', verified: true },
    ],
    ...extra,
  },
})

test('batchPreview trusts only the hub-built verified preview', () => {
  const b = batchPreview(mail())
  assert.equal(b.kind, 'mail_batch')
  assert.equal(b.verb, 'Send')
  assert.equal(b.rows.length, 2)
  assert.equal(b.rows[0].hash, 'ffffffffffff')
  assert.deepEqual(b.rows[1].lines.map((l) => l.label), ['To', 'Cc', 'Subject'])
  assert.equal(b.rows[0].body, 'Thanks.\nSee you.')
  assert.equal(batchPreview({ preview: { ...mail().preview, verified: false } }), null)
  assert.equal(batchPreview({ preview: { ...mail().preview, kind: 'email' } }), null)
  assert.equal(batchPreview({ command: '{"kind":"mail_batch"}' }), null) // free text is never parsed
  assert.equal(batchPreview({ preview: { verified: true, kind: 'mail_batch', rows: [] } }), null)
  assert.equal(batchPreview(null), null)
})

test('batchPreview tolerates hostile rows and caps them', () => {
  const rows = Array.from({ length: 30 }, (_, i) => ({ id: `r${i}`, to: 'not-a-list', subject: 'x'.repeat(5000), body: 7 }))
  rows.push(null, 'junk', { subject: 'no id' })
  const b = batchPreview({ preview: { verified: true, kind: 'mail_batch', action: 'push', rows } })
  assert.equal(b.rows.length, 20)
  assert.equal(b.truncated, true)
  assert.equal(b.verb, 'Save draft')
  assert.ok(b.rows[0].title.length <= 300)
})

test('plan rows show when and how long', () => {
  const b = batchPreview({ preview: { verified: true, kind: 'plan_batch', action: 'calendar', rows: [{ id: 'b0', title: '[IRIS study] HW', when: 'Mon 23 Nov 09:00-10:30', minutes: 90 }] } })
  assert.equal(b.verb, 'Add')
  assert.deepEqual(b.rows[0].lines, [{ label: 'When', value: 'Mon 23 Nov 09:00-10:30' }, { label: 'Length', value: '90 min' }])
})

test('ticks: all on to start, toggling narrows, order follows the card', () => {
  const b = batchPreview(mail())
  let off = new Set()
  assert.deepEqual(tickedIds(b.rows, off), ['a1', 'b2'])
  off = toggled(off, 'a1')
  assert.deepEqual(tickedIds(b.rows, off), ['b2'])
  assert.deepEqual(tickedIds(b.rows, toggled(off, 'b2')), [])
  assert.deepEqual(tickedIds(b.rows, toggled(off, 'a1')), ['a1', 'b2'])
  assert.equal(off.has('a1'), true) // toggled() never mutates
})

test('allow label says exactly what will happen', () => {
  const b = batchPreview(mail())
  assert.equal(allowLabel(b, 2, 2), 'Send 2 emails')
  assert.equal(allowLabel(b, 1, 2), 'Send 1 of 2 emails')
  assert.equal(allowLabel(b, 0, 2), 'Nothing ticked')
  const p = batchPreview({ preview: { verified: true, kind: 'plan_batch', rows: [{ id: 'b0', title: 't', when: 'w', minutes: 30 }] } })
  assert.equal(allowLabel(p, 1, 1), 'Add 1 block')
})

async function loadCard() {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-batch-')), 'bundle.mjs')
  const stub = path.join(path.dirname(out), 'store-stub.js')
  fs.writeFileSync(stub, 'export const actions = { respondToConfirmation() {} }\n')
  await esbuild.build({
    entryPoints: [path.join(ROOT, 'src/components/BatchConfirmCard.jsx')], outfile: out, bundle: true, format: 'esm', platform: 'node',
    jsx: 'automatic', external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent', loader: { '.js': 'jsx' },
    define: { 'import.meta.env': '{"DEV":false}' },
    plugins: [{ name: 'stub-store', setup(b) { b.onResolve({ filter: /lib\/store$/ }, () => ({ path: stub })) } }],
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href)).default
}

test('BatchConfirmCard renders every row in full, ticked, with a labelled body and an honest button', async () => {
  const Card = await loadCard()
  const c = { requestId: 'r1', command: 'SEND 2 emails as you', risk: 'outbound', reason: 'SENDS 2 emails', targetDevice: 'laptop', ...mail() }
  const out = renderToStaticMarkup(React.createElement(Card, { c, batch: batchPreview(c) }))
  assert.equal((out.match(/data-testid="batch-row"/g) || []).length, 2)
  assert.equal((out.match(/type="checkbox"/g) || []).length, 2)
  assert.equal((out.match(/checked=""/g) || []).length, 2)
  assert.match(out, /prof@x\.org/)
  assert.match(out, /c@x\.org/)
  assert.match(out, /See you\./)
  assert.match(out, /#ffffffffffff/)
  assert.match(out, /Send 2 emails/)
  assert.match(out, />Deny</)
  assert.match(out, /Only ticked rows go/)
})

test('BatchConfirmCard escapes hostile text and hides invisible characters', async () => {
  const Card = await loadCard()
  const c = mail()
  c.preview.rows[0].subject = '<img src=x onerror=alert(1)>'
  c.preview.rows[0].body = 'pay now‮ txt.exe'
  const out = renderToStaticMarkup(React.createElement(Card, { c: { requestId: 'r', command: 'x', ...c }, batch: batchPreview(c) }))
  assert.doesNotMatch(out, /<img/)
  assert.match(out, /&lt;img/)
  assert.match(out, /\\u\{202E\}/)
})

test('a truncated batch cannot be approved', async () => {
  const Card = await loadCard()
  const rows = Array.from({ length: 25 }, (_, i) => ({ id: `r${i}`, to: ['a@x.org'], subject: 's', body: 'b' }))
  const c = { requestId: 'r', command: 'x', preview: { verified: true, kind: 'mail_batch', action: 'send', rows } }
  const out = renderToStaticMarkup(React.createElement(Card, { c, batch: batchPreview(c) }))
  assert.match(out, /cannot be approved/)
  assert.match(out, /<button[^>]*disabled=""[^>]*>Send 20 emails/)
})

test('health text: trend, tones and rows', () => {
  assert.equal(trendText(null), 'Not enough days of readings yet')
  assert.equal(trendText({ gb_per_day: -1.6, days_to_full: 12.4 }), 'Losing 1.6 GB a day, full in about 12 days')
  assert.equal(trendText({ gb_per_day: -0.5, days_to_full: null }), 'Losing 0.5 GB a day')
  assert.equal(trendText({ gb_per_day: 3, days_to_full: null }), 'Gaining 3 GB a day')
  assert.equal(trendText({ gb_per_day: 0, days_to_full: null }), 'Steady')
  assert.equal(freeTone(5), 'fail')
  assert.equal(freeTone(15), 'warn')
  assert.equal(freeTone(50), 'ok')
  assert.equal(freeTone(null), 'plain')
  assert.equal(batteryTone(45), 'fail')
  const rows = healthRows({
    report: { disk_free: { free_gb: 50, total_gb: 500, free_pct: 10 }, disks: [{ name: 'WD', health: 'Warning' }], battery: { health_pct: 88, cycles: 200 }, reboot_pending: true, tailscale: { self_online: false, state: 'Stopped' } },
    disk_trend: { gb_per_day: -2, days_to_full: 25 },
  })
  assert.deepEqual(rows.map((r) => r.label), ['Disk space', 'Disk trend', 'Drive', 'Battery', 'Restart', 'Tailscale'])
  assert.equal(rows.find((r) => r.label === 'Drive').tone, 'fail')
  assert.equal(rows.find((r) => r.label === 'Tailscale').tone, 'warn')
  assert.deepEqual(healthRows(null).map((r) => r.label), ['Disk trend'])
})
