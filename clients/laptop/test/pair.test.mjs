// "Pair a device": pure helpers, the vendored QR encoder, and the dialog's panel rendered for every state.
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

const TICKET = {
  id: 't1', code: 'BCDF-GHJK', expires_at: 1000 + 300, hub_id: 'h', listening_beyond_loopback: true,
  addresses: ['ws://100.64.0.2:7865/ws', 'ws://192.168.1.20:7865/ws'],
  qr_payload: 'iris://pair?hub=ws%3A%2F%2F100.64.0.2%3A7865%2Fws&code=BCDFGHJK&h=h',
}

// --- helpers -----------------------------------------------------------------------------------

test('formatCode groups eight letters like ABCD-EFGH and tolerates how it was typed', async () => {
  const { formatCode } = await lib('pair.js')
  assert.equal(formatCode('bcdfghjk'), 'BCDF-GHJK')
  assert.equal(formatCode(' bcdf ghjk '), 'BCDF-GHJK')
  assert.equal(formatCode('BCDF-GHJK'), 'BCDF-GHJK')
  assert.equal(formatCode(null), '')
})

test('countdown: seconds left never go negative and format as m:ss', async () => {
  const { secondsLeft, fmtClock } = await lib('pair.js')
  assert.equal(secondsLeft(1300, 1000 * 1000), 300)
  assert.equal(secondsLeft(1300, 1299.2 * 1000), 1)
  assert.equal(secondsLeft(1300, 2000 * 1000), 0)
  assert.equal(secondsLeft(undefined, 0), 0)
  assert.equal(fmtClock(299), '4:59')
  assert.equal(fmtClock(300), '5:00')
  assert.equal(fmtClock(5), '0:05')
  assert.equal(fmtClock(-3), '0:00')
})

test('pairState: hub status wins; the clock only upgrades waiting to expired', async () => {
  const { pairState } = await lib('pair.js')
  assert.equal(pairState({ ticket: null, error: null }), 'creating')
  assert.equal(pairState({ ticket: null, error: 'x' }), 'error')
  assert.equal(pairState({ ticket: TICKET, status: { status: 'waiting' }, remaining: 100 }), 'waiting')
  assert.equal(pairState({ ticket: TICKET, status: null, remaining: 0 }), 'expired')
  assert.equal(pairState({ ticket: TICKET, status: { status: 'connected' }, remaining: 0 }), 'connected')
  assert.equal(pairState({ ticket: TICKET, status: { status: 'cancelled' }, remaining: 100 }), 'cancelled')
})

// --- QR -----------------------------------------------------------------------------------------

test('QR: the vendored encoder makes a real matrix (finder patterns, size, determinism)', async () => {
  const qrcodegen = (await import(pathToFileURL(path.join(ROOT, 'src/vendor/qrcodegen.js')).href)).default
  const qr = qrcodegen.QrCode.encodeText(TICKET.qr_payload, qrcodegen.QrCode.Ecc.MEDIUM)
  assert.equal((qr.size - 17) % 4, 0)
  assert.ok(qr.size >= 21 && qr.size <= 57)
  for (const [x, y] of [[0, 0], [6, 0], [0, 6], [6, 6], [qr.size - 1, 0], [qr.size - 7, 0], [0, qr.size - 1], [0, qr.size - 7]]) {
    assert.equal(qr.getModule(x, y), true, `finder module ${x},${y}`)
  }
  assert.equal(qr.getModule(1, 1), false) // the finder's light ring
  assert.equal(qr.getModule(3, 3), true) // and its dark centre
  const again = qrcodegen.QrCode.encodeText(TICKET.qr_payload, qrcodegen.QrCode.Ecc.MEDIUM)
  assert.deepEqual(again.modules, qr.modules)
})

test('QR: qrPath returns SVG path data, and null for nothing or too much', async () => {
  const { qrPath } = await lib('qr.js')
  const out = qrPath(TICKET.qr_payload)
  assert.ok(out && out.d.startsWith('M') && out.size > 21)
  assert.match(out.d, /^(M\d+,\d+h1v1h-1z)+$/)
  assert.equal(qrPath(''), null)
  assert.equal(qrPath(null), null)
  assert.equal(qrPath('x'.repeat(5000)), null)
})

test('the QR payload carries the hub address and the one-time code and no long-lived secret', () => {
  assert.match(TICKET.qr_payload, /^iris:\/\/pair\?hub=ws%3A%2F%2F[^&]+&code=[BCDFGHJKLMNPQRSTVWXZ]{8}&h=/)
  assert.doesNotMatch(TICKET.qr_payload, /token|irt_|iat1\./i)
})

// --- the dialog panel -------------------------------------------------------------------------------

test('PairPanel waiting: grouped code, addresses, QR, countdown, cancel', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: TICKET, status: { status: 'waiting' }, remaining: 299 }))
  assert.match(out, /role="dialog"/)
  assert.match(out, /data-state="waiting"/)
  assert.match(out, />BCDF-GHJK</)
  assert.match(out, /ws:\/\/100\.64\.0\.2:7865\/ws/)
  assert.match(out, /ws:\/\/192\.168\.1\.20:7865\/ws/)
  assert.match(out, /data-testid="pair-qr"/)
  assert.match(out, /<path d="M/)
  assert.match(out, /expires in 4:59/)
  assert.match(out, /Waiting for the device/)
  assert.match(out, /Cancel code/)
  assert.match(out, /main\.py --pair/)
  assert.match(out, /aria-label="Pairing code B C D F - G H J K"/)
})

test('PairPanel shows the four safety words big, the display name, and folds address/fingerprint/command under Details', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, words: ['kipuze', 'maridi', 'hahipi', 'tapiki'], hub_display_name: 'IRIS on DESKTOP-OWNER', hub_fingerprint: 'A1B2-C3D4-E5F6' }, status: { status: 'waiting' }, remaining: 200 }))
  assert.match(out, /data-testid="pair-words"/)
  assert.match(out, /kipuze[\s\S]*maridi/)
  assert.match(out, /IRIS on DESKTOP-OWNER/)
  assert.match(out, /Connect to my hub/)
  const details = out.slice(out.indexOf('<details'))
  assert.match(details, /A1B2-C3D4-E5F6/)
  assert.match(details, /ws:\/\/100\.64\.0\.2:7865\/ws/)
  assert.match(details, /main\.py --pair/)
  const outside = out.slice(0, out.indexOf('<details'))
  assert.doesNotMatch(outside, /ws:\/\/|--pair|A1B2-C3D4/)
  // spoofed or malformed words are never shown
  const bad = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, words: ['<b>x</b>', 'y', 'z', 'w'] }, status: { status: 'waiting' }, remaining: 200 }))
  assert.doesNotMatch(bad, /pair-words/)
})

test('PairPanel connected: names the device (escaped, spoofable characters shown) and drops the QR', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: TICKET, status: { status: 'connected', device_name: 'Kitchen <b>laptop</b>‮' }, remaining: 120 }))
  assert.match(out, /data-state="connected"/)
  assert.match(out, /Device connected: Kitchen &lt;b&gt;laptop&lt;\/b&gt;\\u\{202E\}/)
  assert.doesNotMatch(out, /data-testid="pair-qr"/)
  assert.doesNotMatch(out, /Cancel code/)
  assert.doesNotMatch(out, /<b>laptop/)
})

test('PairPanel expired and cancelled offer a new code and hide the QR', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  for (const [status, remaining, text] of [[{ status: 'expired' }, 0, /This code expired/], [{ status: 'cancelled' }, 80, /Code cancelled/]]) {
    const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: TICKET, status, remaining }))
    assert.match(out, text)
    assert.match(out, /Make a new code/)
    assert.doesNotMatch(out, /data-testid="pair-qr"/)
  }
})

test('PairPanel error and creating states', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const err = renderToStaticMarkup(React.createElement(PairPanel, { ticket: null, error: 'Too many open pairing windows.', remaining: 0 }))
  assert.match(err, /role="alert"/)
  assert.match(err, /Too many open pairing windows/)
  assert.match(err, /Try again/)
  const busy = renderToStaticMarkup(React.createElement(PairPanel, { ticket: null, error: null, remaining: 0 }))
  assert.match(busy, /Making a one-time code/)
})

test('PairPanel warns when the hub only listens on this machine, and copes with no addresses', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, addresses: [], listening_beyond_loopback: false }, status: { status: 'waiting' }, remaining: 200 }))
  assert.match(out, /Other devices cannot reach this PC yet/)
  assert.match(out, /Let my other devices reach IRIS/)
  assert.doesNotMatch(out, /HUB_HOST|hub\/\.env/)
  assert.match(out, /did not report a network address/)
})

test('TailscaleOwner is an explicit opt-in: hidden without Tailscale, a button when detected, a note once set', async () => {
  const TailscaleOwner = await load('src/views/AccessPanel.jsx', 'TailscaleOwner')
  const r = (st) => renderToStaticMarkup(React.createElement(TailscaleOwner, { st, busy: false, error: null, onConfirm() {} }))
  assert.equal(r(null), '')
  assert.equal(r({ detected: null }), '')
  const ask = r({ detected: 'me@example.com', matches: false })
  assert.match(ask, /Use me@example\.com as the owner/)
  assert.match(ask, /backup is kept/)
  assert.match(ask, /laptops with a code does not need it/)
  assert.match(r({ detected: 'me@example.com', matches: true }), /limited to me@example\.com/)
})

test('hub-served browser build defaults to its own origin; everything else keeps localhost', async () => {
  const { servingOriginHub } = await lib('config.js')
  assert.equal(servingOriginHub({ protocol: 'http:', host: '100.64.0.2:7865', pathname: '/app/' }), 'ws://100.64.0.2:7865/ws')
  assert.equal(servingOriginHub({ protocol: 'https:', host: 'box.tail1.ts.net', pathname: '/app/index.html' }), 'wss://box.tail1.ts.net/ws')
  assert.equal(servingOriginHub({ protocol: 'http:', host: 'localhost:5173', pathname: '/' }), null) // Vite dev
  assert.equal(servingOriginHub({ protocol: 'file:', host: '', pathname: '/app/index.html' }), null) // Electron
  assert.equal(servingOriginHub({ protocol: 'http:', host: 'x:1', pathname: '/application' }), null)
  assert.equal(servingOriginHub(null), null)
})

test('grant rows say connected or offline in words, not just a dot', async () => {
  const GrantRow = await load('src/views/AccessPanel.jsx', 'GrantRow')
  const base = { id: 'g1', name: 'Kitchen laptop', kind: 'client', scope: 'client', created: 1, last_seen: 1 }
  const on = renderToStaticMarkup(React.createElement(GrantRow, { g: { ...base, live: true }, onRevoked() {} }))
  const off = renderToStaticMarkup(React.createElement(GrantRow, { g: { ...base, live: false }, onRevoked() {} }))
  assert.match(on, /data-live="true"[^>]*>.*connected/s)
  assert.match(off, /data-live="false"[^>]*>.*offline/s)
  assert.doesNotMatch(off, />connected</)
})

test('once redeemed the dialog shows only "Device connected: name": no code, address or QR left', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: TICKET, status: { status: 'connected', device_name: 'Kitchen laptop' }, remaining: 200 }))
  assert.match(out, /Device connected: Kitchen laptop/)
  assert.doesNotMatch(out, /BCDF-GHJK|pair-code|pair-qr|100\.64\.0\.2/)
})

test('the dialog shows the hub fingerprint the new device will ask about', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, hub_fingerprint: 'ABCD-1234-EF56' }, status: { status: 'waiting' }, remaining: 200 }))
  assert.match(out, /data-testid="pair-fingerprint"[^>]*>ABCD-1234-EF56</)
})

test('grant rows are labelled (this computer / laptop / phone / agent) and idle ones are grouped', async () => {
  const { grantLabel, grantState, splitGrants, day, tzHint } = await lib('grants.js')
  const now = 1_800_000_000
  const base = { created: now - 86400, last_seen: now - 60, expires: now + 86400 * 20, kind: 'client', name: 'Alex laptop', scope: 'client' }
  assert.equal(grantLabel({ ...base, name: 'This computer (Command Center)' }), 'this computer')
  assert.equal(grantLabel({ ...base, current: true }), 'this computer')
  assert.equal(grantLabel({ ...base, kind: 'agent' }), 'agent')
  assert.equal(grantLabel({ ...base, kind: 'web' }), 'phone')
  assert.equal(grantLabel({ ...base, platform: 'iOS 18' }), 'phone')
  assert.equal(grantLabel(base), 'laptop')
  assert.equal(grantState(base, now), 'active')
  assert.equal(grantState({ ...base, expires: now - 5 }, now), 'expired')
  assert.equal(grantState({ ...base, last_seen: base.created }, now), 'unused')
  assert.equal(grantState({ ...base, last_seen: null }, now), 'unused')
  assert.equal(grantState({ ...base, created: now - 100 * 86400, last_seen: now - 31 * 86400 }, now), 'stale')
  const { active, idle } = splitGrants([base, { ...base, id: 'b', last_seen: null }, { ...base, id: 'c', expires: now - 1 }, { ...base, id: 'd', created: now - 100 * 86400, last_seen: now - 40 * 86400, live: true }], now)
  assert.deepEqual([active.length, idle.length], [2, 2]) // a connected-now grant is never hidden
  assert.equal(day(0), '-')
  assert.equal(day(86400, 'UTC'), '1970-01-02')
  // local time, not UTC: 2026-11-24 02:42 UTC is still the 23rd on a US Central clock
  const t = Date.UTC(2026, 10, 24, 2, 42) / 1000
  assert.equal(day(t, 'UTC'), '2026-11-24')
  assert.equal(day(t, 'America/Chicago'), '2026-11-23')
  assert.match(tzHint(new Date(t * 1000), 'America/Chicago'), /CST|GMT-6/)
})

test('the Autonomy panel shows the real hub state, never fabricated sample grants', async () => {
  // R17 replaced the sample-data stub: the rows now come from GET /api/autonomy/state (the panel needs the live
  // store, so it cannot be server-rendered here; check the source instead).
  const src = await (await import('node:fs/promises')).readFile(new URL('../src/views/AutonomyPanel.jsx', import.meta.url), 'utf8')
  assert.match(src, /\/api\/autonomy\/state/)
  assert.doesNotMatch(src, /sample data/i)
  assert.doesNotMatch(src, /useState\(\s*SAMPLE|const SAMPLE|MOCK_GRANTS/i)
})

test('grant rows say what they are, when last used and when they expire', async () => {
  const GrantRow = await load('src/views/AccessPanel.jsx', 'GrantRow')
  const now = Date.now() / 1000
  const g = { id: 'g1', name: 'Alex laptop', kind: 'client', scope: 'client', created: now - 86400 * 3, last_seen: now - 7200, expires: now + 86400 * 25, live: false }
  const out = renderToStaticMarkup(React.createElement(GrantRow, { g, onRevoked() {} }))
  assert.match(out, />laptop</)
  assert.match(out, /last used 2 h ago/)
  assert.match(out, /expires \d{4}-\d{2}-\d{2} unless used/)
  const unused = renderToStaticMarkup(React.createElement(GrantRow, { g: { ...g, last_seen: null }, onRevoked() {} }))
  assert.match(unused, /never used/)
  assert.match(unused, />unused</)
})

test('PairPanel prefers the six per-pairing words, falls back to four, never mixes in spoofed ones', async () => {
  const PairPanel = await load('src/components/PairDialog.jsx', 'PairPanel')
  const six = ['sazara', 'sagizi', 'tomegu', 'zodiba', 'vukagu', 'mubema']
  const out = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, words: ['kipuze', 'maridi', 'hahipi', 'tapiki'], pairing_words: six }, status: { status: 'waiting' }, remaining: 200 }))
  assert.match(out, /sazara[\s\S]*mubema/)
  assert.doesNotMatch(out, /kipuze/)
  assert.match(out, /same six words/)
  const fallback = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, words: ['kipuze', 'maridi', 'hahipi', 'tapiki'], pairing_words: ['<b>x</b>', 'a', 'b', 'c', 'd', 'e'] }, status: { status: 'waiting' }, remaining: 200 }))
  assert.match(fallback, /kipuze/)
  assert.match(fallback, /same four words/)
  const five = renderToStaticMarkup(React.createElement(PairPanel, { ticket: { ...TICKET, pairing_words: six.slice(0, 5) }, status: { status: 'waiting' }, remaining: 200 }))
  assert.doesNotMatch(five, /pair-words/)
})
