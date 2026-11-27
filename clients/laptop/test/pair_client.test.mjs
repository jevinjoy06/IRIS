// Electron main process: redeeming a "Pair a device" code, the zero-typing local grant on the hub machine, the
// pasted-QR parser, the plaintext/host policy and the signed hub identity (electron/oauth_core.js) against a fake hub.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { OAuthSession, verifyIdentitySignatureV2, parsePairInput, normalizeHubUrl, hubFingerprint, checkHubUrl, verifyIdentitySignature, signedHost } = require('../electron/oauth_core.js')

const HID = 'hub-aaaa-1111-bbbb'
const KEY = crypto.generateKeyPairSync('ed25519')
const PUB = KEY.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
const KEY2 = crypto.generateKeyPairSync('ed25519') // the hub after `python -m hub keys rotate`
const PUB2 = KEY2.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
const OTHER = crypto.generateKeyPairSync('ed25519').publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
const sign2 = (nonce, host, chan, key = KEY.privateKey, sas = 'sas=1', prefix = 'iris-hub-key-v2') => crypto.sign(null, Buffer.from([prefix, nonce, host, chan, sas].join('|')), key).toString('base64url')
const sign = (nonce, host, chan, key = KEY.privateKey) => crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, host, chan].join('|')), key).toString('base64url')

function memStore() {
  let saved = null
  return { load: () => saved, save: (d) => (saved = d), clear: () => (saved = null), get saved() { return saved } }
}

async function fakeHub({ validCode = 'BCDFGHJK', localOnly = true } = {}) {
  const h = { log: [], used: false }
  h.server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => (body += c))
    req.on('end', () => {
      let json = {}
      try { json = JSON.parse(body || '{}') } catch { /* ignore */ }
      h.log.push({ url: req.url, json, headers: req.headers })
      const send = (code, obj) => res.writeHead(code, { 'Content-Type': 'application/json' }).end(JSON.stringify(obj))
      const grant = (scope) => ({ access_token: 'iat1.A', refresh_token: 'irt_R', expires_in: 900, grant_id: 'g9', proof_key: 'PK', scope, hub_id: h.hubId || HID })
      if (req.url.startsWith('/api/hub-identity')) {
        if (h.noIdentity) return send(404, {})
        const q = new URL(req.url, 'http://x').searchParams
        const host = h.signFor || req.headers.host
        const nonce = q.get('nonce')
        const chan = q.get('chan') || ''
        if (h.rotated) return send(200, { hub_id: h.hubId || HID, pubkey: PUB2, sas: 1, sig: sign(nonce, host, chan, KEY2.privateKey), sig2: sign2(nonce, host, chan, KEY2.privateKey) })
        const out = { hub_id: h.hubId || HID, pubkey: h.badKey ? OTHER : PUB, sas: 1, sig: sign(nonce, host, chan), sig2: sign2(nonce, host, chan) }
        return send(200, h.tamper ? h.tamper(out, { nonce, host, chan }) : out)
      }
      if (req.url === '/oauth/revoke') { h.revoked = true; return send(h.revokeFails ? 500 : 200, {}) }
      if (req.url === '/oauth/pair/redeem') {
        if (json.code === validCode && !h.used) { h.used = true; return send(200, grant('client')) }
        return send(400, { error: 'invalid_grant' })
      }
      if (req.url === '/api/oauth/local_grant') {
        if (localOnly && (!/^(localhost|127\.0\.0\.1)/.test(req.headers.host || '') || req.headers['x-iris-local'] !== 'K'.repeat(40))) return send(403, { detail: 'Only the hub machine itself may use this' })
        return send(200, grant(json.scope))
      }
      return send(404, {})
    })
  })
  await new Promise((r) => h.server.listen(0, '127.0.0.1', r))
  h.url = `ws://127.0.0.1:${h.server.address().port}/ws`
  return h
}

const session = (hub, store, extra = {}) => new OAuthSession({ hubUrl: hub.url, deviceName: 'Alex laptop', store, onPrompt() {}, openUrl() {}, ...extra })

test('pairWithCode verifies the signed identity, redeems once, saves the per-device credential and the key pin', async () => {
  const hub = await fakeHub()
  try {
    const store = memStore()
    const s = session(hub, store)
    const token = await s.pairWithCode('bcdf-ghjk', { expectKey: PUB })
    assert.equal(token, 'iat1.A')
    assert.match(hub.log[0].url, /^\/api\/hub-identity\?nonce=[0-9a-f]{32}&chan=pair$/) // identity first
    assert.deepEqual(hub.log[1].json, { code: 'BCDFGHJK', device_name: 'Alex laptop', platform: process.platform, client_id: 'iris-client' })
    assert.equal(hub.log[1].headers.authorization, undefined)
    assert.equal(store.saved.refresh_token, 'irt_R')
    assert.equal(store.saved.proof_key, 'PK')
    assert.equal(store.saved.hub_id, HID)
    assert.equal(store.saved.hub_key, PUB)
    assert.equal(store.saved.access_token, undefined)
    assert.equal(s.status().signedIn, true)
  } finally {
    hub.server.close()
  }
})

test('a wrong, reused or expired code gives a plain message and saves nothing', async () => {
  const hub = await fakeHub()
  try {
    const store = memStore()
    const s = session(hub, store)
    await assert.rejects(() => s.pairWithCode('ZZZZ-ZZZZ', { expectKey: PUB }), (e) => e.code === 'invalid_grant' && /expired.*already used.*closed/.test(e.message))
    await assert.rejects(() => s.pairWithCode('not a code', { expectKey: PUB }), (e) => e.code === 'bad_code')
    assert.equal(store.saved, null)
    await s.pairWithCode('BCDF-GHJK', { expectKey: PUB })
    await assert.rejects(() => session(hub, memStore()).pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => e.code === 'invalid_grant')
  } finally {
    hub.server.close()
  }
})

test('an old hub without the redeem route says so', async () => {
  const srv = http.createServer((req, res) => res.writeHead(404).end('{}'))
  await new Promise((r) => srv.listen(0, '127.0.0.1', r))
  try {
    const s = new OAuthSession({ hubUrl: `ws://127.0.0.1:${srv.address().port}/ws`, store: memStore(), onPrompt() {}, openUrl() {} })
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => e.code === 'identity_unsigned')
  } finally {
    srv.close()
  }
})

test('the identity is checked BEFORE the code: key mismatch, bad signature, wrong host, unreachable => no code sent', async () => {
  const hub = await fakeHub()
  try {
    const cases = [
      [{}, { expectKey: OTHER }, 'hub_mismatch'], // QR pinned another key
      [{ badKey: true }, { expectKey: OTHER }, 'identity_bad_signature'], // key swapped, signature no longer matches
      [{ signFor: 'evil.example:7865' }, { expectKey: PUB }, 'identity_bad_signature'], // signed for a different dialed host
      [{ noIdentity: true }, { expectKey: PUB }, 'identity_unsigned'],
    ]
    for (const [flags, opts, code] of cases) {
      Object.assign(hub, { badKey: false, signFor: null, noIdentity: false }, flags)
      hub.log.length = 0
      const store = memStore()
      await assert.rejects(() => session(hub, store).pairWithCode('BCDF-GHJK', opts), (e) => e.code === code, code)
      assert.equal(hub.log.some((r) => r.url === '/oauth/pair/redeem'), false, `${code}: the code was sent`)
      assert.equal(store.saved, null)
    }
    assert.equal(hub.used, false)
  } finally {
    hub.server.close()
  }
})

test('a hub id that changes at redeem revokes the minted grant, says so, and stores nothing', async () => {
  const hub = await fakeHub()
  try {
    const s = session(hub, memStore())
    const origFetch = s.fetch
    // identity says HID; the redeem response (not signed) comes from a "different" hub id
    s.fetch = async (url, init) => {
      const res = await origFetch(url, init)
      if (String(url).endsWith('/oauth/pair/redeem')) {
        const body = await res.json()
        return { status: res.status, json: async () => ({ ...body, hub_id: 'forged-hub-id-0000' }) }
      }
      return res
    }
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => e.code === 'hub_mismatch' && /was revoked/.test(e.message))
    assert.equal(hub.revoked, true)
    assert.equal(s.status().signedIn, false)
    hub.used = false
    hub.revokeFails = true
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => /WARNING: could not revoke/.test(e.message))
  } finally {
    hub.server.close()
  }
})

test('pairing with no pin and no confirmed key is refused without any request', async () => {
  const hub = await fakeHub()
  try {
    await assert.rejects(() => session(hub, memStore()).pairWithCode('BCDF-GHJK'), (e) => e.code === 'no_pin')
    assert.equal(hub.log.length, 0)
    const ident = await session(hub, memStore()).verifiedIdentity()
    assert.equal(ident.pubkey, PUB)
    assert.equal(hubFingerprint(ident.pubkey), hubFingerprint(PUB))
    assert.match(hubFingerprint(PUB), /^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$/)
    // confirmed fingerprint path: the owner accepted this key
    await session(hub, memStore()).pairWithCode('BCDF-GHJK', { confirmedKey: ident.pubkey })
  } finally {
    hub.server.close()
  }
})

test('local owner: verifies the hub key from this account data dir, then sends the owner-only secret once', async () => {
  const hub = await fakeHub()
  try {
    const store = memStore()
    const s = session(hub, store, { localOwner: true, localSecret: () => 'K'.repeat(40), localHubKey: () => PUB })
    assert.equal(await s.getAccessToken(), 'iat1.A')
    assert.match(hub.log[0].url, /^\/api\/hub-identity/) // identity first, THEN the secret
    assert.equal(hub.log[1].url, '/api/oauth/local_grant')
    assert.equal(hub.log[1].json.scope, 'client admin')
    assert.equal(hub.log[1].headers['x-iris-local'], 'K'.repeat(40))
    assert.equal(hub.log[1].headers.origin, undefined)
    assert.equal(store.saved.refresh_token, 'irt_R')
  } finally {
    hub.server.close()
  }
})

test('local owner never sends the secret to a service that is not the hub installed for this user', async () => {
  const hub = await fakeHub()
  try {
    const wrongKey = session(hub, memStore(), { localOwner: true, localSecret: () => 'K'.repeat(40), localHubKey: () => OTHER })
    await assert.rejects(() => wrongKey.getAccessToken(), (e) => e.code === 'hub_mismatch')
    const noPub = session(hub, memStore(), { localOwner: true, localSecret: () => 'K'.repeat(40), localHubKey: () => null })
    await assert.rejects(() => noPub.getAccessToken(), (e) => e.code === 'no_local_hub_key')
    hub.signFor = 'evil.example:1'
    const relayed = session(hub, memStore(), { localOwner: true, localSecret: () => 'K'.repeat(40), localHubKey: () => PUB })
    await assert.rejects(() => relayed.getAccessToken(), (e) => e.code === 'identity_bad_signature')
    assert.equal(hub.log.some((r) => r.headers['x-iris-local']), false)
  } finally {
    hub.server.close()
  }
})

test('local owner without a readable key file never calls the hub and says why', async () => {
  const hub = await fakeHub()
  try {
    const s = session(hub, memStore(), { localOwner: true, localSecret: () => null, localHubKey: () => PUB })
    await assert.rejects(() => s.getAccessToken(), (e) => e.code === 'no_local_key')
    assert.equal(hub.log.length, 0)
  } finally {
    hub.server.close()
  }
})

test('local owner refused by the hub is reported, not retried forever', async () => {
  const hub = await fakeHub()
  try {
    const s = session(hub, memStore(), { localOwner: true, localSecret: () => 'x'.repeat(40), localHubKey: () => PUB })
    const real = s.fetch
    s.fetch = async (url, init) => (String(url).includes('local_grant') ? { status: 403, json: async () => ({ detail: 'no' }) } : real(url, init))
    await assert.rejects(() => s.getAccessToken(), (e) => /did not accept this app/.test(e.message))
  } finally {
    hub.server.close()
  }
})

test('parsePairInput understands a code, an address plus code, and the pasted QR payload (with the key pin)', () => {
  assert.deepEqual(parsePairInput('BCDF-GHJK'), { hubUrl: null, code: 'BCDFGHJK', hubId: null, key: null })
  assert.deepEqual(parsePairInput('bcdf ghjk'), { hubUrl: null, code: 'BCDFGHJK', hubId: null, key: null })
  assert.deepEqual(parsePairInput('100.64.0.2 BCDF-GHJK'), { hubUrl: 'ws://100.64.0.2:7865/ws', code: 'BCDFGHJK', hubId: null, key: null })
  const q = parsePairInput(`iris://pair?hub=ws%3A%2F%2F100.100.2.3%3A7865%2Fws&code=bcdfghjk&h=${HID}&k=${PUB}`)
  assert.deepEqual(q, { hubUrl: 'ws://100.100.2.3:7865/ws', code: 'BCDFGHJK', hubId: HID, key: PUB })
  assert.equal(parsePairInput('iris://pair?code=BCDFGHJK&k=short').key, null)
  assert.deepEqual(parsePairInput('iris://pair?code=short'), { hubUrl: null, code: null, hubId: null, key: null })
  assert.equal(parsePairInput('hello').code, null)
  assert.equal(parsePairInput('hello').hubUrl, null)
  assert.equal(normalizeHubUrl('https://x.ts.net'), 'wss://x.ts.net/ws')
  assert.equal(normalizeHubUrl(''), null)
})

test('the QR link is not a privileged deep link (iris://pair does nothing by itself)', () => {
  const { parseDeepLink } = require('../electron/lib/deeplink.js')
  assert.equal(parseDeepLink('iris://pair?hub=ws%3A%2F%2Fx&code=BCDFGHJK'), null)
})

test('plaintext pairing to a public or LAN address is refused before anything is sent; --insecure opts in', async () => {
  const hub = await fakeHub()
  try {
    for (const url of ['ws://8.8.8.8:7865/ws', 'ws://192.168.1.5:7865/ws', 'ws://127.evil.com:7865/ws']) {
      const s = new OAuthSession({ hubUrl: url, store: memStore(), onPrompt() {}, openUrl() {} })
      await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => e.code === 'insecure_hub' && /plaintext/.test(e.message))
    }
    assert.equal(hub.log.length, 0)
    assert.throws(() => parsePairInput('8.8.8.8 BCDF-GHJK'), (e) => e.code === 'insecure_hub')
    assert.equal(normalizeHubUrl('192.168.1.5', true), 'ws://192.168.1.5:7865/ws')
  } finally {
    hub.server.close()
  }
})

test('the shared host-policy fixture gives the same answer as the Python client for every case', () => {
  const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..', '..', 'tests', 'data', 'hub_host_cases.json')
  const { cases } = JSON.parse(fs.readFileSync(file, 'utf8'))
  assert.ok(cases.length > 30)
  for (const c of cases) {
    let got = true
    try { checkHubUrl(c.url) } catch { got = false }
    assert.equal(got, c.allowed, c.url)
  }
})

test('identity signatures bind nonce, dialed host and channel; the signed host drops default ports', () => {
  const sig = sign('ab'.repeat(16), '100.64.0.1:7865', 'pair')
  assert.equal(verifyIdentitySignature(PUB, sig, 'ab'.repeat(16), '100.64.0.1:7865', 'pair'), true)
  assert.equal(verifyIdentitySignature(PUB, sig, 'cd'.repeat(16), '100.64.0.1:7865', 'pair'), false)
  assert.equal(verifyIdentitySignature(PUB, sig, 'ab'.repeat(16), 'evil:7865', 'pair'), false)
  assert.equal(verifyIdentitySignature(PUB, sig, 'ab'.repeat(16), '100.64.0.1:7865', 'other'), false)
  assert.equal(verifyIdentitySignature(OTHER, sig, 'ab'.repeat(16), '100.64.0.1:7865', 'pair'), false)
  assert.equal(verifyIdentitySignature('not-a-key', sig, 'ab', 'h', 'pair'), false)
  assert.equal(signedHost('wss://Box.ts.net:443/ws'), 'box.ts.net')
  assert.equal(signedHost('ws://user@100.64.0.1:7865/ws'), '100.64.0.1:7865')
})

test('a paired app verifies the pinned key on every connection (throttled) and keeps its credential when it changes', async () => {
  const hub = await fakeHub()
  try {
    const store = memStore()
    let now = 1_000_000
    const s = session(hub, store, { now: () => now })
    await s.pairWithCode('BCDF-GHJK', { expectKey: PUB })
    s.invalidate()
    now += 14 * 60_000 // access token expired: a refresh would be needed; the pin is checked first
    hub.log.length = 0
    // refresh route is not faked: only the identity call matters here
    await s.getAccessToken().catch(() => {})
    assert.ok(hub.log.some((r) => /^\/api\/hub-identity\?nonce=[0-9a-f]{32}&chan=conn$/.test(r.url)), 'runtime identity check uses chan=conn')
    const n = hub.log.filter((r) => r.url.startsWith('/api/hub-identity')).length
    await s.getAccessToken().catch(() => {})
    assert.equal(hub.log.filter((r) => r.url.startsWith('/api/hub-identity')).length, n) // at most once a minute
    now += 61_000
    hub.rotated = true // the hub's key changed (rotation or impostor)
    await assert.rejects(() => s.getAccessToken(), (e) => e.code === 'hub_key_changed' && /HUB KEY CHANGED/.test(e.message) && /rotation/.test(e.message) && /impersonating/.test(e.message) && /RE-PIN/.test(e.message))
    assert.equal(store.saved.refresh_token, 'irt_R') // nothing deleted: re-pairing is deliberate
    assert.equal(store.saved.hub_key, PUB)
  } finally {
    hub.server.close()
  }
})

test('re-pinning after a key change needs the typed confirmation, even with a QR that carries the new key', async () => {
  const hub = await fakeHub()
  try {
    hub.rotated = true
    const store = memStore()
    const s = session(hub, store)
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB2, previousKey: PUB }), (e) => e.code === 'key_changed' && e.oldFingerprint === hubFingerprint(PUB) && e.newFingerprint === hubFingerprint(PUB2) && /HUB KEY CHANGED/.test(e.message))
    assert.equal(hub.log.some((r) => r.url === '/oauth/pair/redeem'), false) // no code sent
    assert.equal(store.saved, null)
    await session(hub, store).pairWithCode('BCDF-GHJK', { expectKey: PUB2, previousKey: PUB, confirmedChange: true })
    assert.equal(store.saved.hub_key, PUB2)
    // an unchanged key never asks
    hub.rotated = false
    hub.used = false
    await session(hub, memStore()).pairWithCode('BCDF-GHJK', { previousKey: PUB })
  } finally {
    hub.server.close()
  }
})

// ---- sig2 (review-v1-hub-c F1): sas only from a verified sig2; no fallback to v1 + the unsigned body sas ----
async function identityWith(tamper) {
  const hub = await fakeHub()
  try {
    hub.tamper = tamper
    return await session(hub, memStore()).verifiedIdentity().then((i) => ({ ok: i }), (e) => ({ err: e }))
  } finally {
    hub.server.close()
  }
}

test('sig2: an honest hub verifies and sas comes from the signature', async () => {
  const r = await identityWith(null)
  assert.equal(r.ok.pubkey, PUB)
  assert.equal(r.ok.sas, true)
})

test('sig2: stripped sig2 (v1 sig + sas=1 body left intact) is refused, no v1 fallback', async () => {
  const r = await identityWith((o) => { delete o.sig2; return o })
  assert.equal(r.err.code, 'identity_unsigned')
  assert.match(r.err.message, /sig2/)
})

test('sig2: stripped sig2 and sas together are refused', async () => {
  const r = await identityWith((o) => { delete o.sig2; delete o.sas; return o })
  assert.equal(r.err.code, 'identity_unsigned')
})

test('sig2: a flipped or missing unsigned sas flag is a hard refusal, not a downgrade (SA-AUTH-04)', async () => {
  let r = await identityWith((o) => ({ ...o, sas: 0 }))
  assert.equal(r.err.code, 'identity_unsigned')
  r = await identityWith((o) => { delete o.sas; return o })
  assert.equal(r.err.code, 'identity_unsigned')
})

test('sig2: a v1 signature presented as sig2 is refused', async () => {
  const r = await identityWith((o) => ({ ...o, sig2: o.sig }))
  assert.equal(r.err.code, 'identity_bad_signature')
})

test('sig2: a signature over sas=0 or a wrong prefix is refused', async () => {
  let r = await identityWith((o, { nonce, host, chan }) => ({ ...o, sig2: sign2(nonce, host, chan, KEY.privateKey, 'sas=0') }))
  assert.equal(r.err.code, 'identity_bad_signature')
  r = await identityWith((o, { nonce, host, chan }) => ({ ...o, sig2: sign2(nonce, host, chan, KEY.privateKey, 'sas=1', 'iris-hub-key-v1') }))
  assert.equal(r.err.code, 'identity_bad_signature')
})

test('sig2: signed for another host, another channel, or by another key is refused', async () => {
  let r = await identityWith((o, { nonce, chan }) => ({ ...o, sig2: sign2(nonce, 'evil.example:7865', chan) }))
  assert.equal(r.err.code, 'identity_bad_signature')
  r = await identityWith((o, { nonce, host }) => ({ ...o, sig2: sign2(nonce, host, 'probe') }))
  assert.equal(r.err.code, 'identity_bad_signature')
  r = await identityWith((o, { nonce, host, chan }) => ({ ...o, sig2: sign2(nonce, host, chan, KEY2.privateKey) }))
  assert.equal(r.err.code, 'identity_bad_signature')
})

test('sig2: a replayed answer for an earlier nonce is refused', async () => {
  const r = await identityWith((o, { host, chan }) => ({ ...o, sig2: sign2('ab'.repeat(16), host, chan) }))
  assert.equal(r.err.code, 'identity_bad_signature')
})

test('sig2: garbage sig2 values are refused without throwing out of the verifier', async () => {
  for (const bad of ['', '!!!', 'A'.repeat(86), 7, null, ['x'], {}]) {
    const r = await identityWith((o) => ({ ...o, sig2: bad }))
    assert.ok(r.err && /identity_/.test(r.err.code), String(bad))
  }
  assert.equal(verifyIdentitySignatureV2(PUB, 'x', 'n', 'h', 'c'), false)
  assert.equal(verifyIdentitySignatureV2('short', sign2('n', 'h', 'c'), 'n', 'h', 'c'), false)
})

test('sig2: a refused identity sends no pairing code', async () => {
  const hub = await fakeHub()
  try {
    hub.tamper = (o) => { delete o.sig2; return o }
    await assert.rejects(() => session(hub, memStore()).pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => e.code === 'identity_unsigned')
    assert.ok(!hub.log.some((l) => l.url === '/oauth/pair/redeem'))
  } finally {
    hub.server.close()
  }
})
