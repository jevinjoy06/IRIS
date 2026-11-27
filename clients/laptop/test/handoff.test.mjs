// Handoff offers (R2-01 H3): pure logic plus a static render of the card with the store stubbed out.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { addOffer, answerFrame, countdown, dropOffer, humanSize, isExpired, MAX_OFFERS, offerView, pruneOffers, summary } from '../src/lib/handoff.js'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

const NOW = 1_800_000_000_000
const frame = (over = {}) => ({
  type: 'handoff_offer', id: 'abc123', from: 'Desktop', expires: NOW / 1000 + 600,
  artifacts: [
    { kind: 'url', value: 'https://example.org/paper/12?token=secret' },
    { kind: 'file', name: 'notes.pdf', size: 2048, sha256: 'f'.repeat(64) },
    { kind: 'app', value: 'Notepad' },
  ],
  ...over,
})

test('offerView shows link host, file name and size, app name; never a query string or a path', () => {
  const o = offerView(frame())
  assert.deepEqual(o.items.map((i) => i.kind), ['url', 'file', 'app'])
  assert.equal(o.items[0].label, 'example.org/paper/12')
  assert.doesNotMatch(JSON.stringify(o), /secret/)
  assert.equal(o.items[1].detail, 'File 2.0 KB')
  assert.equal(o.from, 'Desktop')
})

test('offerView drops unusable items and unusable frames', () => {
  const o = offerView(frame({ artifacts: [{ kind: 'url', value: 'javascript:alert(1)' }, { kind: 'url', value: 'file:///c:/x' }, { kind: 'bogus' }, null, { kind: 'app', value: 'Notepad' }] }))
  assert.deepEqual(o.items.map((i) => i.label), ['Notepad'])
  assert.equal(offerView(frame({ artifacts: [{ kind: 'url', value: 'javascript:1' }] })), null)
  assert.equal(offerView({ id: '', artifacts: [] }), null)
  assert.equal(offerView(null), null)
  assert.equal(offerView(frame({ id: 7 })), null)
  assert.equal(offerView(frame({ artifacts: Array.from({ length: 30 }, () => ({ kind: 'app', value: 'A' })) })).items.length, 8)
})

test('expiry: countdown, expired offers are never added and are pruned', () => {
  const o = offerView(frame())
  assert.equal(countdown(o, NOW), '10:00')
  assert.equal(countdown(o, NOW + 540_000), '1:00')
  assert.equal(isExpired(o, NOW + 599_000), false)
  assert.equal(isExpired(o, NOW + 600_000), true)
  assert.deepEqual(addOffer([], frame(), NOW + 601_000), [])
  assert.deepEqual(pruneOffers([o], NOW + 601_000), [])
  assert.equal(pruneOffers([o], NOW).length, 1)
})

test('list keeps one entry per id, newest first, capped; result drops it', () => {
  let l = []
  l = addOffer(l, frame({ id: 'a' }), NOW)
  l = addOffer(l, frame({ id: 'a', from: 'Phone' }), NOW)
  assert.equal(l.length, 1)
  assert.equal(l[0].from, 'Phone')
  for (const id of ['b', 'c', 'd', 'e']) l = addOffer(l, frame({ id }), NOW)
  assert.equal(l.length, MAX_OFFERS)
  assert.equal(l[0].id, 'e')
  assert.deepEqual(dropOffer(l, 'e').map((x) => x.id), ['d', 'c'])
})

test('answers carry only the type and the id', () => {
  assert.deepEqual(answerFrame('abc', true), { type: 'handoff_accept', id: 'abc' })
  assert.deepEqual(answerFrame('abc', false), { type: 'handoff_decline', id: 'abc' })
})

test('humanSize and summary', () => {
  assert.equal(humanSize(0), '0 B')
  assert.equal(humanSize(5 * 1024 * 1024), '5.0 MB')
  assert.equal(humanSize('x'), '')
  assert.equal(summary(offerView(frame())), 'Continue from Desktop: 3 items')
  assert.equal(summary(offerView(frame({ from: '', artifacts: [{ kind: 'app', value: 'A' }] }))), 'Continue: 1 item')
})

async function loadCard() {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-handoff-')), 'bundle.mjs')
  const stub = path.join(path.dirname(out), 'store-stub.js')
  fs.writeFileSync(stub, 'export const hub = { on() { return () => {} }, send() {} }\n')
  await esbuild.build({
    entryPoints: [path.join(ROOT, 'src/components/HandoffCard.jsx')], outfile: out, bundle: true, format: 'esm', platform: 'node',
    jsx: 'automatic', external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent', loader: { '.js': 'jsx' },
    define: { 'import.meta.env': '{"DEV":false}' },
    plugins: [{ name: 'stub-store', setup(b) { b.onResolve({ filter: /lib\/store$/ }, () => ({ path: stub })) } }],
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return await import(pathToFileURL(out).href)
}

test('HandoffOffers renders the offer with Accept / Decline, escapes text, and renders nothing when empty', async () => {
  const { HandoffOffers } = await loadCard()
  const hostile = offerView(frame({ from: '<img src=x onerror=alert(1)>', artifacts: [{ kind: 'file', name: '<b>x</b>.txt', size: 1 }] }))
  const out = renderToStaticMarkup(React.createElement(HandoffOffers, { offers: [offerView(frame()), hostile], now: NOW, onAnswer() {} }))
  assert.equal((out.match(/data-testid="handoff-card"/g) || []).length, 2)
  assert.match(out, />Accept</)
  assert.match(out, />Decline</)
  assert.match(out, /Nothing opens until you accept/)
  assert.match(out, /10:00/)
  assert.match(out, /example\.org\/paper\/12/)
  assert.doesNotMatch(out, /<img/)
  assert.doesNotMatch(out, /<b>x/)
  assert.equal(renderToStaticMarkup(React.createElement(HandoffOffers, { offers: [], now: NOW, onAnswer() {} })), '')
})
