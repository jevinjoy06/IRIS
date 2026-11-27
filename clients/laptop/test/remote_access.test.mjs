// R4-01c: the remote-access switch view logic and panel.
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
const lib = (f) => import(pathToFileURL(path.join(ROOT, 'src/lib', f)).href)

async function load(rel, name) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-pair-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href))[name]
}


test('view states: Tailscale missing, signed out, connected on/off, hand-set HUB_HOST, unreadable', async () => {
  const { remoteAccessView: v } = await lib('remoteAccess.js')
  assert.equal(v(null), null)
  assert.deepEqual([v({ tailscale: 'missing' }).state, v({ tailscale: 'missing' }).canToggle, v({ tailscale: 'missing' }).button], ['missing', false, 'Get Tailscale'])
  assert.equal(v({ tailscale: 'signed_out' }).canToggle, false)
  assert.match(v({ tailscale: 'signed_out' }).text, /Sign in to Tailscale/)
  const on = v({ tailscale: 'connected', mode: 'tailscale', display_name: 'IRIS on DESK' })
  assert.deepEqual([on.canToggle, on.on], [true, true])
  assert.match(on.text, /IRIS on DESK/)
  assert.equal(v({ tailscale: 'connected', mode: 'off' }).on, false)
  assert.equal(v({ host_override: true, tailscale: 'connected', mode: 'tailscale' }).canToggle, false)
})

test('a pending restart explains itself, differently when the hub restarts by itself', async () => {
  const { remoteAccessView: v } = await lib('remoteAccess.js')
  assert.match(v({ tailscale: 'connected', mode: 'tailscale', restart_needed: true, auto_restart: true }).restart, /restarts by itself/)
  assert.match(v({ tailscale: 'connected', mode: 'tailscale', restart_needed: true, auto_restart: false }).restart, /Restart hub/)
  assert.equal(v({ tailscale: 'connected', mode: 'tailscale', restart_needed: false }).restart, null)
})

test('panel: checkbox wording, disabled until Tailscale is up, no developer words, hidden when unreadable', async () => {
  const RemoteAccessSwitch = await load('src/views/AccessPanel.jsx', 'RemoteAccessSwitch')
  const draw = (ra, extra = {}) => renderToStaticMarkup(React.createElement(RemoteAccessSwitch, { ra, busy: false, error: null, onChange() {}, ...extra }))
  assert.equal(draw(null), '')
  const on = draw({ tailscale: 'connected', mode: 'tailscale', display_name: 'IRIS on DESK' })
  assert.match(on, /Let my other devices reach IRIS \(over Tailscale only\)/)
  assert.match(on, /checked/)
  assert.doesNotMatch(on, /disabled/)
  assert.match(draw({ tailscale: 'missing' }), /disabled/)
  assert.match(draw({ tailscale: 'missing' }), /href="https:\/\/tailscale\.com\/download"/)
  for (const html of [on, draw({ tailscale: 'signed_out' }), draw({ host_override: true })]) assert.doesNotMatch(html, /HUB_HOST|\.env|0\.0\.0\.0|ws:\/\//)
})
