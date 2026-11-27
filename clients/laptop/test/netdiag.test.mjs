// R4-04a: connection diagnosis ladder. Same fixture rows as tests/test_netdiag.py (JS and Python must agree).
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const here = path.dirname(fileURLToPath(import.meta.url))
const repo = path.join(here, '..', '..', '..')
const FIX = JSON.parse(fs.readFileSync(path.join(repo, 'tests', 'fixtures', 'netdiag_cases.json'), 'utf8'))
const ts = (n) => JSON.parse(fs.readFileSync(path.join(repo, 'tests', 'fixtures', 'tailscale', `${n}.json`), 'utf8'))
const { diagnose, gatherFacts, runDiagnosis, clearCache, relativeAgo, CACHE_MS } = require('../electron/lib/netdiag.js')

for (const c of FIX.cases) {
  test(`fixture: ${c.name}`, () => {
    const r = diagnose(c.facts)
    assert.equal(r.state, c.expect)
    assert.equal(r.id, c.id)
  })
}

test('the fixture covers all ten states plus the all-clear', () => {
  assert.deepEqual([...new Set(FIX.cases.map((c) => c.expect))].sort((a, b) => a - b), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
})

const deps = (over = {}) => ({ tailscaleStatus: async () => ts('running_peers'), tcpProbe: async () => 'open', getJson: async () => null, ...over })
const ctx = (over = {}) => ({ hubUrl: 'ws://100.101.102.120:7865/ws', ...over })

test('gatherFacts: Tailscale missing, signed out, hub peer missing, peer offline, relay', async () => {
  const d1 = diagnose(await gatherFacts(ctx(), deps({ tailscaleStatus: async () => ({ missing: true }) })))
  assert.equal(d1.state, 1)
  const d2 = diagnose(await gatherFacts(ctx(), deps({ tailscaleStatus: async () => ts('needs_login') })))
  assert.equal(d2.state, 2)
  assert.equal(d2.facts.backend_state, 'NeedsLogin')
  assert.equal(diagnose(await gatherFacts(ctx({ hubUrl: 'ws://100.101.102.199:7865/ws' }), deps())).state, 3)
  const off = diagnose(await gatherFacts(ctx({ hubUrl: 'ws://100.101.102.140:7865/ws' }), deps({ now: Date.parse('2026-11-20T08:00:00Z') })))
  assert.equal(off.state, 4)
  assert.equal(off.facts.last_seen, '2 h ago')
  const relay = ts('running_peers')
  const peer = Object.values(relay.Peer).find((p) => p.HostName === 'HUB-OWNER')
  Object.assign(peer, { Relay: 'fra', CurAddr: '' })
  assert.equal(diagnose(await gatherFacts(ctx({ connected: true }), deps({ tailscaleStatus: async () => relay }))).state, 10)
})

test('gatherFacts: refused port, key mismatch against the pin, a LAN address is not judged by the peer list', async () => {
  assert.equal(diagnose(await gatherFacts(ctx(), deps({ tcpProbe: async () => 'refused' }))).state, 5)
  assert.equal(diagnose(await gatherFacts(ctx({ hubUrl: 'ws://192.168.1.20:7865/ws' }), deps({ tcpProbe: async () => 'refused' }))).state, 5)
  assert.equal(diagnose(await gatherFacts(ctx({ hubUrl: 'ws://192.168.1.20:7865/ws' }), deps())).state, 0)
  // a signed identity reply carrying a key that is not the pinned one
  const crypto = require('crypto')
  const k = crypto.generateKeyPairSync('ed25519')
  const pub = k.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
  const getJson = async (host, port, p) => {
    const nonce = new URL(`http://x${p}`).searchParams.get('nonce')
    return { pubkey: pub, sig: crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, `${host}:${port}`, ''].join('|')), k.privateKey).toString('base64url') }
  }
  const mism = diagnose(await gatherFacts(ctx({ pinnedKey: 'A'.repeat(43) }), deps({ getJson })))
  assert.equal(mism.state, 6)
  assert.equal(diagnose(await gatherFacts(ctx({ pinnedKey: pub }), deps({ getJson }))).state, 0)
  // an unsigned or garbled reply never counts as a mismatch
  assert.equal(diagnose(await gatherFacts(ctx({ pinnedKey: pub }), deps({ getJson: async () => ({ pubkey: pub, sig: 'xx' }) }))).state, 0)
})

test('gatherFacts: OAuth removal, degraded Ollama and safe mode come from the caller', async () => {
  assert.equal(diagnose(await gatherFacts(ctx({ closeCode: 4401, refreshError: 'invalid_grant' }), deps())).state, 7)
  assert.equal(diagnose(await gatherFacts(ctx({ closeCode: 4401, refreshError: 'invalid_grant', oauthDevice: false }), deps())).state, 0)
  assert.equal(diagnose(await gatherFacts(ctx({ connected: true, hubStatus: { ollama: { status: 'degraded' } } }), deps())).state, 8)
  const sm = diagnose(await gatherFacts(ctx({ connected: true, hubStatus: { safe_mode: { active: true, reason: 'crash loop' } } }), deps()))
  assert.equal(sm.state, 9)
  assert.equal(sm.facts.reason, 'crash loop')
})

test('a loopback hub never calls tailscale', async () => {
  const d = deps({ tailscaleStatus: async () => assert.fail('must not run tailscale for a local hub'), tcpProbe: async () => 'refused' })
  assert.equal(diagnose(await gatherFacts({ hubUrl: 'ws://localhost:7865/ws' }, d)).state, 5)
})

test('results are cached for 15 s per hub address, force bypasses', async () => {
  clearCache()
  let calls = 0
  const d = deps({ tcpProbe: async () => (calls++, 'refused'), clock: () => now })
  let now = 1000
  assert.equal((await runDiagnosis(ctx(), d)).state, 5)
  now += CACHE_MS - 1
  await runDiagnosis(ctx(), d)
  assert.equal(calls, 1)
  await runDiagnosis(ctx({ force: true }), d)
  assert.equal(calls, 2)
  now += CACHE_MS + 1
  await runDiagnosis(ctx(), d)
  assert.equal(calls, 3)
  await runDiagnosis(ctx({ hubUrl: 'ws://100.101.102.110:7865/ws' }), d)
  assert.equal(calls, 4)
  clearCache()
})

test('relativeAgo wording', () => {
  const now = Date.parse('2026-11-20T10:00:00Z')
  assert.equal(relativeAgo('2026-11-20T09:59:30Z', now), 'a moment ago')
  assert.equal(relativeAgo('2026-11-20T09:30:00Z', now), '30 min ago')
  assert.equal(relativeAgo('2026-11-20T06:00:00Z', now), '4 h ago')
  assert.equal(relativeAgo('2026-11-15T06:00:00Z', now), '5 days ago')
  assert.equal(relativeAgo('nonsense', now), null)
})
