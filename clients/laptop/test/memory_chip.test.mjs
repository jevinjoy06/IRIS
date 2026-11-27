// R3-07b: the memory chip renders only when facts_used is non-empty; Forget calls the API request builder.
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

async function load(rel) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-chip-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href)).default
}
const lib = await import(pathToFileURL(path.join(ROOT, 'src/lib/memoryChip.js')).href)
const html = (C, props) => renderToStaticMarkup(React.createElement(C, props))

test('no chip when facts_used is empty, missing or malformed', async () => {
  const MemoryChip = await load('src/components/MemoryChip.jsx')
  for (const v of [[], undefined, null, 'x', [{}], [{ id: 'a', text: 'x' }], [{ id: 1, text: '  ' }]]) assert.equal(html(MemoryChip, { factsUsed: v }), '', JSON.stringify(v))
})

test('chip shows a count and, when opened, each fact with provenance and a labelled Forget button', async () => {
  const MemoryChip = await load('src/components/MemoryChip.jsx')
  const facts = [{ id: 1, text: 'Lives in Austin', provenance: 'You told me on November 3rd' }, { id: 2, text: 'Has a dog <b>Rex</b>' }]
  const closed = html(MemoryChip, { factsUsed: facts })
  assert.match(closed, /memory: 2 things/)
  assert.doesNotMatch(closed, /Lives in Austin/)
  const open = html(MemoryChip, { factsUsed: facts, defaultOpen: true })
  assert.match(open, /Lives in Austin/)
  assert.match(open, /You told me on November 3rd/)
  assert.match(open, /Has a dog &lt;b&gt;Rex&lt;\/b&gt;/) // escaped, never injected
  assert.equal((open.match(/>Forget</g) || []).length, 2)
  assert.match(html(MemoryChip, { factsUsed: [facts[0]] }), /memory: 1 thing</)
})

test('Forget archives the fact through the facts API (reversible), with the id encoded', () => {
  assert.deepEqual(lib.forgetRequest(7), { path: '/api/facts/7', method: 'PATCH', body: { tier: 'archive' } })
  assert.equal(lib.factsUsedPath('a/b c'), '/api/conversations/a%2Fb%20c/facts_used')
})

test('normalizeFactsUsed caps the list and field lengths', () => {
  const many = Array.from({ length: 20 }, (_, i) => ({ id: i, text: 'x'.repeat(500), provenance: 'p'.repeat(500) }))
  const out = lib.normalizeFactsUsed(many)
  assert.equal(out.length, 8)
  assert.equal(out[0].text.length, 200)
  assert.equal(out[0].provenance.length, 120)
})
