// R4-02a: find my hub on the tailnet. Fixture `tailscale status --json` cases are shared with the hub tests
// (tests/fixtures/tailscale). No network beyond a loopback http server, no real tailscale.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const here = path.dirname(fileURLToPath(import.meta.url))
const fixture = (n) => JSON.parse(fs.readFileSync(path.join(here, '..', '..', '..', 'tests', 'fixtures', 'tailscale', `${n}.json`), 'utf8'))
const { discoverHubs, probeHub, ownPeers, tailscaleStatus, sanitizeName, MAX_PEERS, PROBE_CONCURRENCY } = require('../electron/lib/discover.js')
const { wordsFor, loadWords } = require('../electron/lib/safety_words.js')

const sign = (key, nonce, host, chan = '') => crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, host, chan].join('|')), key).toString('base64url')
const pubOf = (key) => crypto.createPublicKey(key).export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')

// a fake network of hubs: ip -> { key, name } ; `get` behaves like httpGetJson
function fakeNet(hubs, { badSig = new Set(), inflight = { cur: 0, max: 0 }, log = [] } = {}) {
  return async ({ host, port, path: p }) => {
    log.push({ host, port, path: p })
    inflight.cur++
    inflight.max = Math.max(inflight.max, inflight.cur)
    await new Promise((r) => setTimeout(r, 5))
    inflight.cur--
    const hub = hubs[host]
    if (!hub) return null
    const nonce = new URL(`http://x${p}`).searchParams.get('nonce')
    const signer = badSig.has(host) ? crypto.generateKeyPairSync('ed25519').privateKey : hub.key
    return { hub_id: `hub-${host}`, pubkey: pubOf(hub.key), sig: sign(signer, nonce, `${host}:${port}`), display_name: hub.name, words: 'amber falcon' }
  }
}

const newKey = () => crypto.generateKeyPairSync('ed25519').privateKey

test('only the owner\'s own online peers are probed; foreign-user and offline nodes are not', () => {
  const peers = ownPeers(fixture('running_peers'))
  assert.deepEqual(peers.map((p) => p.hostname).sort(), ['HUB-OWNER', 'LAPTOP-OWNER'])
  assert.deepEqual(ownPeers(fixture('needs_login')), [])
  assert.deepEqual(ownPeers(fixture('stopped')), [])
  assert.deepEqual(ownPeers(fixture('running_self_only')), [])
  assert.deepEqual(ownPeers(null), [])
})

test('40 own peers: at most 32 are probed, at most 8 at a time', async () => {
  const st = fixture('running_self_only')
  st.Peer = {}
  for (let i = 0; i < 40; i++) st.Peer[`nodekey:${i}`] = { HostName: `PC${i}`, UserID: st.Self.UserID, Online: true, TailscaleIPs: [`100.100.0.${i + 1}`] }
  assert.equal(ownPeers(st).length, MAX_PEERS)
  const log = []
  const inflight = { cur: 0, max: 0 }
  const res = await discoverHubs({ status: st, includeLoopback: false, get: fakeNet({}, { inflight, log }) })
  assert.equal(res.probed, 32)
  assert.equal(log.length, 32)
  assert.ok(inflight.max <= PROBE_CONCURRENCY && inflight.max > 1, `max in flight ${inflight.max}`)
})

test('a hub is found on an own peer; bad signature dropped; the same hub via two routes appears once', async () => {
  const keyA = newKey()
  const keyB = newKey()
  const hubs = { '100.101.102.120': { key: keyA, name: 'IRIS on HUB-OWNER' }, '100.101.102.110': { key: keyB, name: 'Evil' }, '127.0.0.1': { key: keyA, name: 'IRIS on HUB-OWNER' } }
  const res = await discoverHubs({ status: fixture('running_peers'), get: fakeNet(hubs, { badSig: new Set(['100.101.102.110']) }) })
  assert.equal(res.tailscale, 'connected')
  assert.equal(res.hubs.length, 1)
  const h = res.hubs[0]
  assert.equal(h.name, 'IRIS on HUB-OWNER')
  assert.deepEqual(h.words, wordsFor(pubOf(keyA)))
  assert.notEqual(h.wordsText, 'amber · falcon', 'words come from the verified key, not from the reply')
  assert.match(h.fingerprint, /^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$/)
  assert.match(h.url, /^ws:\/\/(127\.0\.0\.1|100\.101\.102\.120):7865\/ws$/)
})

test('discovery only ever issues GET /api/hub-identity: no code, no token, nothing else', async () => {
  const log = []
  await discoverHubs({ status: fixture('running_peers'), get: fakeNet({ '127.0.0.1': { key: newKey(), name: 'x' } }, { log }) })
  assert.ok(log.length >= 3)
  for (const l of log) assert.match(l.path, /^\/api\/hub-identity\?nonce=[0-9a-f]{32}$/)
})

test('tailscale states: missing CLI, signed out, error', async () => {
  const enoent = (bin, args, opts, cb) => cb(Object.assign(new Error('spawn tailscale ENOENT'), { code: 'ENOENT' }))
  assert.deepEqual(await tailscaleStatus({ exec: enoent }), { missing: true })
  let seen
  const bad = (bin, args, opts, cb) => ((seen = { args, opts }), cb(null, 'not json', ''))
  assert.ok((await tailscaleStatus({ exec: bad })).error)
  assert.deepEqual(seen.args, ['status', '--json'])
  assert.equal(seen.opts.timeout, 3000)
  const ok = (bin, args, opts, cb) => cb(null, JSON.stringify(fixture('needs_login')), '')
  const res = await discoverHubs({ exec: ok, get: fakeNet({}) })
  assert.equal(res.tailscale, 'signed_out')
  assert.equal((await discoverHubs({ exec: enoent, get: fakeNet({}) })).tailscale, 'missing')
})

test('the hub on this very PC is found over loopback with a real http round trip', async () => {
  const key = newKey()
  const server = http.createServer((req, res) => {
    const nonce = new URL(req.url, 'http://x').searchParams.get('nonce')
    res.setHeader('content-type', 'application/json')
    res.end(JSON.stringify({ hub_id: 'h1', pubkey: pubOf(key), sig: sign(key, nonce, req.headers.host), display_name: 'IRIS on HERE‮\n' }))
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  try {
    const port = server.address().port
    const res = await discoverHubs({ status: { missing: true }, port })
    assert.equal(res.hubs.length, 1)
    assert.equal(res.hubs[0].name, 'IRIS on HERE')
    assert.equal(res.hubs[0].url, `ws://127.0.0.1:${port}/ws`)
  } finally {
    server.close()
  }
})

test('a reply with a wrong key, a short key or no signature is ignored', async () => {
  const key = newKey()
  const mk = (over) => async ({ host, path: p }) => {
    const nonce = new URL(`http://x${p}`).searchParams.get('nonce')
    return { pubkey: pubOf(key), sig: sign(key, nonce, `${host}:7865`), ...over }
  }
  assert.ok(await probeHub({ ip: '100.64.0.5', get: mk({}) }))
  assert.equal(await probeHub({ ip: '100.64.0.5', get: mk({ pubkey: 'AAAA' }) }), null)
  assert.equal(await probeHub({ ip: '100.64.0.5', get: mk({ sig: undefined }) }), null)
  assert.equal(await probeHub({ ip: '100.64.0.5', get: async () => null }), null)
})

test('display names are sanitized labels', () => {
  assert.equal(sanitizeName('  IRIS   on\tPC\u0000 '), 'IRIS on PC')
  assert.equal(sanitizeName('a'.repeat(100)).length, 40)
  assert.equal(sanitizeName(undefined), '')
})

test('safety words: shared vectors with the Python side, list is 2048 distinct and identical on both sides', () => {
  const vec = { AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8: ['kipuze', 'maridi', 'hahipi', 'tapiki'], __________________________________________8: ['ripuge', 'roberu', 'vagede', 'dogohe'], BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc: ['harozo', 'nazumu', 'vetura', 'pimibu'] }
  for (const [k, w] of Object.entries(vec)) assert.deepEqual(wordsFor(k), w)
  assert.equal(wordsFor('AAAA'), null)
  const words = loadWords()
  assert.equal(new Set(words).size, 2048)
  const hubCopy = fs.readFileSync(path.join(here, '..', '..', '..', 'hub', 'safety_words.txt'), 'utf8')
  assert.equal(hubCopy, fs.readFileSync(path.join(here, '..', 'electron', 'lib', 'safety_words.txt'), 'utf8'))
})

test('per-pairing safety words: shared vectors with the Python side, depend on the code, refuse bad input', async () => {
  const { pairingWords } = await import('node:module').then((m) => m.createRequire(import.meta.url)('../electron/lib/safety_words.js'))
  const k1 = 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8'
  assert.deepEqual(pairingWords(k1, 'BCDF-GHJK'), ['sazara', 'sagizi', 'tomegu', 'zodiba', 'vukagu', 'mubema'])
  assert.deepEqual(pairingWords(k1, 'mnpq rstv'), ['gokipa', 'bosisa', 'mohusi', 'habuhu', 'vurine', 'regave'])
  assert.deepEqual(pairingWords('__________________________________________8', 'BCDF-GHJK'), ['nurefa', 'pahuvu', 'meruda', 'vizitu', 'horezu', 'zobuzi'])
  assert.deepEqual(pairingWords('BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc', 'BCDF-GHJK'), ['gesizo', 'fitoza', 'riroha', 'hazaga', 'budeda', 'zonumi'])
  assert.notDeepEqual(pairingWords(k1, 'BCDFGHJL'), pairingWords(k1, 'BCDFGHJK'))
  assert.deepEqual(pairingWords(k1, 'BCDF-GHJK', 4), pairingWords(k1, 'BCDF-GHJK').slice(0, 4))
  for (const bad of ['', null, 'BCD', 'BCDF-GHJ1', 'BCDF-GHJKL', '<script>']) assert.equal(pairingWords(k1, bad), null, String(bad))
  assert.equal(pairingWords('AAAA', 'BCDF-GHJK'), null)
  assert.equal(pairingWords(k1, 'BCDF-GHJK', 7), null)
})
