// The dashboard's credential path (electron/auth.js) against a fake hub, using the real shared oauth_core.js.
import test from 'node:test'
import assert from 'node:assert/strict'
import http from 'node:http'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import crypto from 'node:crypto'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { authMode, createHubAuth, makeKeyReader } = require('../electron/auth.js')
const oauthCore = require('../../laptop/electron/oauth_core.js')

const b64u = (b) => Buffer.from(b).toString('base64url')
const SECRET = 's'.repeat(40)

function memStore() {
  let v = null
  return { load: () => v, save: (d) => { v = d }, clear: () => { v = null } }
}

function keypair() {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519')
  return { privateKey, pub: b64u(publicKey.export({ format: 'der', type: 'spki' }).subarray(-32)) }
}

// fake hub: signed identity bound to the host dialed, and local_grant that wants X-IRIS-Local
async function fakeHub(keys) {
  const seen = { local: [] }
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://x')
    const send = (c, o) => res.writeHead(c, { 'Content-Type': 'application/json' }).end(JSON.stringify(o))
    if (url.pathname === '/api/hub-identity') {
      const nonce = url.searchParams.get('nonce')
      const chan = url.searchParams.get('chan')
      const msg = Buffer.from(['iris-hub-key-v1', nonce, req.headers.host.toLowerCase(), chan].join('|'))
      return send(200, { pubkey: keys.pub, sig: b64u(crypto.sign(null, msg, keys.privateKey)), hub_id: 'h1' })
    }
    if (url.pathname === '/api/oauth/local_grant') {
      seen.local.push(req.headers['x-iris-local'])
      if (req.headers['x-iris-local'] !== SECRET) return send(403, { error: 'forbidden' })
      return send(200, { access_token: 'iat1.dash', refresh_token: 'irt_1', expires_in: 900, grant_id: 'g9' })
    }
    return send(404, {})
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  return { seen, server, port: server.address().port }
}

function keyDir(secret, pub) {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), 'dash-keys-'))
  if (secret) fs.writeFileSync(path.join(d, 'local_owner.key'), secret + '\n')
  if (pub) fs.writeFileSync(path.join(d, 'hub_signing.pub'), pub + '\n')
  return d
}

test('authMode: token wins; loopback hub = local owner; remote hub = none', () => {
  assert.equal(authMode({ hub_token: 't', hub_ws: 'ws://100.64.0.5:7865/ws' }), 'token')
  assert.equal(authMode({}), 'local')
  assert.equal(authMode({ hub_ws: 'ws://127.0.0.1:7865/ws' }), 'local')
  assert.equal(authMode({ hub_ws: 'ws://localhost.evil.com:7865/ws' }), 'none')
  assert.equal(authMode({ hub_ws: 'ws://100.64.0.5:7865/ws' }), 'none')
  assert.equal(authMode({ hub_ws: 'not a url' }), 'none')
  assert.equal(authMode({ auth: 'none' }), 'none')
})

test('makeKeyReader ignores missing/short files', () => {
  const d = keyDir('short', null)
  assert.equal(makeKeyReader([d])('local_owner.key'), null)
  assert.equal(makeKeyReader([d, keyDir(SECRET, null)])('local_owner.key'), SECRET)
})

test('local mode: no token typed, gets an access token from the hub itself and stores a grant', async () => {
  const keys = keypair()
  const hub = await fakeHub(keys)
  const store = memStore()
  const auth = createHubAuth({ cfg: { hub_ws: `ws://127.0.0.1:${hub.port}/ws` }, oauthCore, store, keyDirs: [keyDir(SECRET, keys.pub)], deviceName: 'dash' })
  assert.equal(auth.mode, 'local')
  assert.deepEqual(await auth.getToken(), { token: 'iat1.dash' })
  assert.equal(store.load().refresh_token, 'irt_1')
  hub.server.close()
})

test('SECURITY: a different service on the port (wrong signing key) never receives the owner secret', async () => {
  const impostor = await fakeHub(keypair())
  const auth = createHubAuth({ cfg: { hub_ws: `ws://127.0.0.1:${impostor.port}/ws` }, oauthCore, store: memStore(), keyDirs: [keyDir(SECRET, keypair().pub)], deviceName: 'dash' })
  const r = await auth.getToken()
  assert.equal(r.token, null)
  assert.equal(r.code, 'hub_mismatch')
  assert.deepEqual(impostor.seen.local, [])
  impostor.server.close()
})

test('missing key files: clear error, nothing sent', async () => {
  const keys = keypair()
  const hub = await fakeHub(keys)
  const auth = createHubAuth({ cfg: { hub_ws: `ws://127.0.0.1:${hub.port}/ws` }, oauthCore, store: memStore(), keyDirs: [keyDir(null, null)], deviceName: 'dash' })
  const r = await auth.getToken()
  assert.equal(r.token, null)
  assert.equal(r.code, 'no_local_key')
  assert.deepEqual(hub.seen.local, [])
  hub.server.close()
})

test('hub down: error mentions the address, no crash', async () => {
  const keys = keypair()
  const hub = await fakeHub(keys)
  const port = hub.port
  await new Promise((r) => hub.server.close(r))
  const auth = createHubAuth({ cfg: { hub_ws: `ws://127.0.0.1:${port}/ws` }, oauthCore, store: memStore(), keyDirs: [keyDir(SECRET, keys.pub)], deviceName: 'dash' })
  const r = await auth.getToken()
  assert.equal(r.token, null)
  assert.match(r.error, /cannot verify which hub|cannot reach the hub/)
})

test('token mode and remote-without-token', async () => {
  assert.deepEqual(await createHubAuth({ cfg: { hub_token: 'abc' } }).getToken(), { token: 'abc' })
  const r = await createHubAuth({ cfg: { hub_ws: 'ws://100.64.0.5:7865/ws' } }).getToken()
  assert.equal(r.token, null)
  assert.match(r.error, /hub_token/)
})
