import test from 'node:test'
import assert from 'node:assert/strict'
import { riskLabel, riskTone, statusInfo, diffLines, canApprove } from '../src/lib/skills.js'

test('unknown risk class fails closed to the strictest wording', () => {
  assert.equal(riskLabel('none'), 'Runs without asking')
  assert.equal(riskLabel('spend'), 'Asks first: can spend money')
  for (const r of [undefined, 'weird', '']) { assert.equal(riskTone(r), 'warn'); assert.match(riskLabel(r), /^Asks first/) }
})

test('status info covers every loader status and defaults to invalid', () => {
  for (const s of ['approved', 'pending', 'disabled', 'blocked', 'invalid']) assert.ok(statusInfo(s)[0])
  assert.equal(statusInfo('x')[0], 'Invalid')
})

test('diffLines drops file headers and classifies lines', () => {
  const d = '--- approved\n+++ current\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n'
  assert.deepEqual(diffLines(d).map((l) => l.kind), ['hunk', 'ctx', 'del', 'add'])
  assert.deepEqual(diffLines(''), [])
})

test('approve needs the exact typed name and a valid skill', () => {
  const s = { name: 'study-setup', status: 'pending', sha256: 'a'.repeat(64) }
  assert.equal(canApprove(s, 'study-setup'), true)
  assert.equal(canApprove(s, 'Study-setup'), false)
  assert.equal(canApprove(s, ''), false)
  assert.equal(canApprove({ ...s, status: 'invalid' }, 'study-setup'), false)
  assert.equal(canApprove({ ...s, sha256: null }, 'study-setup'), false)
  assert.equal(canApprove(null, 'x'), false)
})

// Render smoke: the view compiles and shows the empty state without a network (effects do not run in SSR).
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

test('SkillsView bundles and renders its header and loading state', async () => {
  const require = createRequire(import.meta.url)
  const esbuild = require('esbuild')
  const React = require('react')
  const { renderToStaticMarkup } = require('react-dom/server')
  const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-skills-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, 'src/views/SkillsView.jsx')], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent', define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  const View = (await import(pathToFileURL(out).href)).default
  const html = renderToStaticMarkup(React.createElement(View))
  assert.match(html, /Skills/)
  assert.match(html, /Voice cannot approve a skill/)
})
