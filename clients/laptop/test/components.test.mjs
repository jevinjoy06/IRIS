// Component tests: bundle the JSX with esbuild (already a Vite dependency) and render to static markup.
// Effects do not run in server rendering, so the scroll-to-end gate itself is covered by the Playwright flows
// (e2e/ui/connections.spec.mjs); here we check what is shown, escaped and labelled.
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
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-cmp-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  // Resolve react from the project, not from the temp directory.
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href)).default
}

const html = (C, props) => renderToStaticMarkup(React.createElement(C, props))

test('ConnectorPreview: email shows recipients, subject, body and the unsend warning, with hidden characters visible', async () => {
  const ConnectorPreview = await load('src/components/ConnectorPreview.jsx')
  const { connectorPreview } = await import(pathToFileURL(path.join(ROOT, 'src/lib/preview.js')).href)
  const preview = connectorPreview({ tool: 'google_send_mail', preview: { kind: 'email', to: ['prof@x.org‮'], subject: 'Extension <b>please</b>', body: 'Dear Prof,\n\nThanks.', account: 'me@x.org' } })
  const out = html(ConnectorPreview, { preview })
  assert.match(out, /data-kind="email"/)
  assert.match(out, /prof@x\.org\\u\{202E\}/)
  assert.match(out, /Extension &lt;b&gt;please&lt;\/b&gt;/) // escaped by React, never injected
  assert.match(out, /Dear Prof,/)
  assert.match(out, /cannot be unsent/)
  assert.match(out, /1 hidden or unusual character/)
  assert.match(out, /aria-label="Message"/)
  assert.doesNotMatch(out, /<b>please/)
})

test('ConnectorPreview: calendar invitation lists attendees and shows the time zone', async () => {
  const ConnectorPreview = await load('src/components/ConnectorPreview.jsx')
  const { connectorPreview } = await import(pathToFileURL(path.join(ROOT, 'src/lib/preview.js')).href)
  const preview = connectorPreview({ preview: { kind: 'calendar', title: 'Study group', start: '2026-11-21T15:00:00Z', end: '2026-11-21T16:30:00Z', attendees: ['a@x.org', 'b@x.org'] } }, 'America/New_York')
  const out = html(ConnectorPreview, { preview })
  assert.match(out, /Calendar invitation/)
  assert.match(out, /Invites 2 people/)
  assert.match(out, /a@x\.org, b@x\.org/)
  assert.match(out, /10:00/)
  assert.match(out, /Times are shown in your time zone/)
})

test('ConnectorPreview: doc write shows the text to write in a labelled, focusable box', async () => {
  const ConnectorPreview = await load('src/components/ConnectorPreview.jsx')
  const { connectorPreview } = await import(pathToFileURL(path.join(ROOT, 'src/lib/preview.js')).href)
  const preview = connectorPreview({ preview: { kind: 'doc', title: 'Notes', mode: 'replace', body: 'Everything new' } })
  const out = html(ConnectorPreview, { preview })
  assert.match(out, /Replace the whole document/)
  assert.match(out, /aria-label="Text to write"/)
  assert.match(out, /Everything new/)
  assert.match(out, /overwrites/)
})
