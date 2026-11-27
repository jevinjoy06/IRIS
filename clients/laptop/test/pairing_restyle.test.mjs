// Pairing screens share the main app's visual language, keep the strict CSP, and the four live-test fixes.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const require = createRequire(import.meta.url)
const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8')
const S = require('../electron/onboarding-steps.js')
const { envLabel, discoverHubs } = require('../electron/lib/discover.js')
const src = (f) => import(pathToFileURL(path.join(ROOT, 'src/lib', f)).href)
// rest.js imports extensionless siblings: bundle it first
async function bundled(rel) {
  const esbuild = require('esbuild')
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-rest-')), 'b.mjs')
  await esbuild.build({ entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', logLevel: 'silent' })
  return import(pathToFileURL(out).href)
}

// ---- same visual language ------------------------------------------------------------------------------
function tokens(css, light) {
  const re = light ? /:root\[data-theme='light'\]\s*\{([^}]*)\}|prefers-color-scheme: light\)\s*\{\s*:root\s*\{([^}]*)\}/ : /:root\s*\{([^}]*)\}/
  const m = re.exec(css)
  const body = m[1] || m[2]
  const out = {}
  for (const t of body.matchAll(/--([a-z0-9-]+):\s*([^;]+);/g)) out[t[1]] = t[2].trim().replace(/\s+/g, ' ')
  return out
}
const SHARED = ['line', 'line-strong', 'wash', 'ink-0', 'ink-1', 'ink-2', 'ink-3', 'ink-alert', 'ink-danger', 'tx', 'tx-2', 'tx-3', 'accent-rgb', 'attn', 'danger', 'ok', 'listen', 'ice', 'accent', 'on-accent', 'page', 'page-tx', 'shadow-raised']

test('onboarding.css carries the main app colour tokens, dark and light, unchanged', () => {
  const app = read('src/index.css')
  const ob = read('electron/onboarding.css')
  for (const light of [false, true]) {
    const a = tokens(app, light)
    const o = tokens(ob, light)
    for (const k of SHARED) assert.equal(o[k], a[k], `${light ? 'light' : 'dark'} --${k}`)
  }
})

test('onboarding.css uses the app fonts, radii and focus ring, and no leftover standalone palette', () => {
  const ob = read('electron/onboarding.css')
  assert.match(ob, /'Onest Variable'/)
  assert.match(ob, /'JetBrains Mono Variable'/)
  assert.match(ob, /--r-ctl: 10px; --r-card: 16px/)
  assert.match(ob, /:focus-visible \{ outline: 2px solid var\(--accent\)/)
  for (const f of ['onest-latin-wght-normal.woff2', 'jetbrains-mono-latin-wght-normal.woff2']) assert.ok(fs.existsSync(path.join(ROOT, 'electron/fonts', f)), f)
  assert.doesNotMatch(ob, /#5b7cff|#06070b|#0c0e17/i)
})

test('the wizard page: strict CSP with no inline style or script, external stylesheet', () => {
  const html = read('electron/onboarding.html')
  const csp = /Content-Security-Policy" content="([^"]*)"/.exec(html)[1]
  assert.match(csp, /default-src 'none'/)
  assert.match(csp, /style-src 'self'(;|$)/)
  assert.match(csp, /script-src 'self'(;|$)/)
  assert.doesNotMatch(csp, /unsafe-inline|unsafe-eval|\*/)
  assert.doesNotMatch(html, /<style[\s>]/)
  assert.doesNotMatch(html, /\sstyle="/)
  assert.doesNotMatch(html, /\son[a-z]+="/)
  assert.match(html, /<link rel="stylesheet" href="onboarding\.css"/)
  assert.doesNotMatch(read('electron/onboarding.js'), /setAttribute\('style'|\.cssText|innerHTML/)
})

// ---- find your hub ---------------------------------------------------------------------------------------
test('hub card: name, address WITH port, environment badge and the short fingerprint', () => {
  const live = S.hubCard({ name: 'IRIS on PC', url: 'ws://100.64.0.5:7865/ws', address: '100.64.0.5:7865', env: 'production', fingerprint: 'AB12-CD34-EF56' })
  const stg = S.hubCard({ name: 'IRIS on PC', url: 'ws://100.64.0.5:7866/ws', env: 'staging', fingerprint: '1111-2222-3333' })
  assert.deepEqual([live.address, live.badge, live.fingerprint], ['100.64.0.5:7865', 'PRODUCTION', 'AB12-CD34-EF56'])
  assert.deepEqual([stg.address, stg.badge, stg.env], ['100.64.0.5:7866', 'STAGING', 'staging'])
  assert.notEqual(live.address, stg.address)
  assert.equal(S.hubCard({ name: 'x', url: 'ws://h:1/ws', env: '<script>' }).env, 'unknown')
  assert.equal(S.hubCard(null), null)
})

test('the page draws every hub with textContent and a staging badge class', () => {
  const js = read('electron/onboarding.js')
  const draw = js.slice(js.indexOf('fh.hubs.forEach'), js.indexOf('const hub = fh.picked'))
  assert.match(draw, /badge\.className = `env \$\{c\.env\}`/)
  assert.doesNotMatch(draw, /innerHTML/)
  assert.match(read('electron/onboarding.css'), /\.env\.staging \{ --env: var\(--env-staging\)/)
})

test('discovery: env label from the hub, else the port; both ports probed', () => {
  assert.equal(envLabel('staging', 7865), 'staging')
  assert.equal(envLabel('PRODUCTION', 7866), 'production')
  assert.equal(envLabel(undefined, 7866), 'staging')
  assert.equal(envLabel('whatever', 7865), 'unknown')
  assert.match(read('electron/shell.js'), /discoverHubs\(\{ ports: \[7865, 7866\] \}\)/)
})

test('discoverHubs with two ports lists the live and the staging hub on one PC separately', async () => {
  const mk = () => crypto.generateKeyPairSync('ed25519')
  const pub = (k) => k.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
  const hubs = { 7865: { k: mk(), env: 'production' }, 7866: { k: mk(), env: 'staging' } }
  const get = async ({ host, port, path: p }) => {
    const nonce = /nonce=([0-9a-f]+)/.exec(p)[1]
    const h = hubs[port]
    const sig = crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, `${host}:${port}`, ''].join('|')), h.k.privateKey).toString('base64url')
    return { pubkey: pub(h.k), sig, display_name: 'IRIS on PC', env: h.env, hub_id: 'h' }
  }
  const res = await discoverHubs({ status: { missing: true }, ports: [7865, 7866], get })
  assert.deepEqual(res.hubs.map((h) => [h.address, h.env]).sort(), [['127.0.0.1:7865', 'production'], ['127.0.0.1:7866', 'staging']])
  assert.equal(res.probed, 2)
})

test('the six words and the code are still gated: no args before the words are confirmed', () => {
  let st = S.findhub.found(S.findhub.init(), { hubs: [{ name: 'a', url: 'ws://100.64.0.5:7865/ws', pubkey: 'k', fingerprint: 'F' }] })
  assert.equal(S.findhub.args(st, 'BCDF-GHJK'), null)
  st = S.findhub.showWords(st, ['aa', 'bb', 'cc', 'dd', 'ee', 'ff'])
  assert.equal(S.findhub.args(st, 'BCDF-GHJK'), null)
  st = S.findhub.confirmWords(st, true)
  assert.equal(S.findhub.args(st, 'BCDF-GHJK').code, 'BCDFGHJK')
  const html = read('electron/onboarding.html')
  assert.match(html, /id="f-ready" class="hidden"/)
  assert.match(html, /id="f-words" class="hidden panel"/)
})

test('typed address: the port is explained and the resolved host:port is shown before sending', () => {
  const html = read('electron/onboarding.html')
  assert.match(html, /placeholder="100\.64\.0\.5"/)
  assert.match(html, /The port is needed/)
  assert.match(html, /id="url-resolved"/)
  const a = S.resolveAddress('100.64.0.5')
  assert.deepEqual([a.hostPort, a.defaulted], ['100.64.0.5:7865', true])
  const b = S.resolveAddress('http://pc.tail1234.ts.net:7866')
  assert.deepEqual([b.hostPort, b.defaulted, b.stagingPort, b.plaintextRefused], ['pc.tail1234.ts.net:7866', false, true, false])
  assert.equal(S.resolveAddress('8.8.8.8:7865').plaintextRefused, true)
  assert.equal(S.resolveAddress('8.8.8.8:7865', true).plaintextRefused, false)
  assert.equal(S.resolveAddress('https://hub.example.com').hostPort, 'hub.example.com:443')
  assert.equal(S.resolveAddress('').empty, true)
  assert.equal(S.resolveAddress('ftp://x').ok, false)
})

// ---- 429 and combined access state ----------------------------------------------------------------------
test('429 "Too many failed attempts" becomes a friendly explanation with the retry time', async () => {
  const { friendlyError, isRateLimited, retryAfterSeconds } = await bundled('src/lib/rest.js')
  assert.equal(isRateLimited(429, 'Too many failed attempts'), true)
  assert.equal(isRateLimited(401, 'Too many failed attempts'), false)
  assert.match(friendlyError(429, 'Too many failed attempts'), /Wait a minute and try again/)
  assert.match(friendlyError(429, 'Too many failed attempts', 45), /Wait 45 seconds/)
  assert.match(friendlyError(429, 'Too many failed attempts', 150), /Wait 3 minutes/)
  assert.doesNotMatch(friendlyError(429, 'Too many failed attempts'), /Too many failed attempts/)
  assert.equal(retryAfterSeconds('30'), 30)
  assert.equal(retryAfterSeconds(null), null)
  assert.equal(retryAfterSeconds('Wed, 21 Oct 2026 07:28:30 GMT', Date.parse('Wed, 21 Oct 2026 07:28:00 GMT')), 30)
  assert.equal(friendlyError(500, 'x'), 'The hub hit an error (500). Try again; if it keeps happening, check the Log.')
})

test('Devices & access shows the friendly 429 note instead of the raw error', () => {
  const panel = read('src/views/AccessPanel.jsx')
  assert.match(panel, /res\.status === 429/)
  assert.match(panel, /data-testid="rate-limited"/)
})

test('Settings Access: paired but unreachable is one clear state with Retry and what to check', async () => {
  const { accessView, hubHostPort } = await src('accessState.js')
  const ok = accessView({ auth: 'oauth', connected: true, hubUrl: 'ws://100.64.0.5:7865/ws' })
  assert.deepEqual([ok.tone, ok.label, ok.retry], ['ok', 'Paired (OAuth)', false])
  const down = accessView({ auth: 'oauth', connected: false, hubUrl: 'ws://100.64.0.5:7865/ws' })
  assert.equal(down.tone, 'fail')
  assert.equal(down.label, 'Paired (OAuth), but your hub is not reachable at 100.64.0.5:7865')
  assert.equal(down.retry, true)
  const text = down.checks.join(' ')
  for (const re of [/running/, /Tailscale/, /firewall/, /7865/]) assert.match(text, re)
  assert.match(accessView({ auth: 'oauth', connected: false, hubUrl: 'ws://pc.ts.net/ws' }).checks.join(' '), /no port/)
  assert.equal(hubHostPort('ws://[fd7a:115c:a1e0::1]:7866/ws').hostPort, '[fd7a:115c:a1e0::1]:7866')
  assert.equal(hubHostPort('nonsense'), null)
  assert.match(read('src/views/SettingsView.jsx'), /<AccessState \/>/)
})
