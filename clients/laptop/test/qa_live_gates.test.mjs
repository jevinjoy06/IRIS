// QA-LIVE-01/03: pairing never reports a lockout, the typed-address probe, least-privilege "Pair again", no Labs-only polling.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import http from 'node:http'
import fs from 'node:fs'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { OAuthSession } = require('../electron/oauth_core.js')
const read = (p) => fs.readFileSync(new URL(p, import.meta.url), 'utf8')

const HID = 'hub-aaaa-1111-bbbb'
const KEY = crypto.generateKeyPairSync('ed25519')
const PUB = KEY.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
const sign = (nonce, host, chan) => crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, host, chan].join('|')), KEY.privateKey).toString('base64url')

async function hub(redeem) {
  const h = { calls: 0 }
  h.server = http.createServer((req, res) => {
    req.on('data', () => {})
    req.on('end', () => {
      const send = (c, o) => res.writeHead(c, { 'Content-Type': 'application/json' }).end(JSON.stringify(o))
      if (req.url.startsWith('/api/hub-identity')) {
        const q = new URL(req.url, 'http://x').searchParams
        const sig2 = crypto.sign(null, Buffer.from(['iris-hub-key-v2', q.get('nonce'), req.headers.host, q.get('chan') || '', 'sas=1'].join('|')), KEY.privateKey).toString('base64url')
        return send(200, { hub_id: HID, pubkey: PUB, sas: 1, sig: sign(q.get('nonce'), req.headers.host, q.get('chan') || ''), sig2 })
      }
      if (req.url === '/oauth/pair/redeem') {
        h.calls += 1
        const [status, body] = redeem(h.calls)
        return send(status, body)
      }
      return send(404, {})
    })
  })
  await new Promise((r) => h.server.listen(0, '127.0.0.1', r))
  h.url = `ws://127.0.0.1:${h.server.address().port}/ws`
  return h
}
const memStore = () => {
  let s = null
  return { load: () => s, save: (d) => (s = d), clear: () => (s = null) }
}

test('a queued-out pairing attempt says "still checking" with the wait, never "too many attempts", and the code stays usable', async () => {
  const h = await hub((n) => (n === 1 ? [429, { error: 'slow_down', retry_after: 12 }] : [200, { access_token: 'iat1.A', refresh_token: 'irt_APP', expires_in: 900, grant_id: 'g1', proof_key: 'PK', hub_id: HID }]))
  try {
    const s = new OAuthSession({ hubUrl: h.url, deviceName: 'PC', store: memStore(), onPrompt() {}, openUrl() {} })
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => {
      assert.equal(e.code, 'slow_down')
      assert.equal(e.retryAfter, 12)
      assert.match(e.message, /still checking an earlier try/)
      assert.match(e.message, /12 seconds/)
      assert.doesNotMatch(e.message, /too many attempts|fresh code/i)
      return true
    })
    await s.pairWithCode('BCDF-GHJK', { expectKey: PUB }) // the same code works on the next try
    assert.equal(h.calls, 2)
  } finally {
    h.server.close()
  }
})

test('"Pair again" for a remote device asks client scope; only the hub PC app asks admin', () => {
  const main = read('../electron/main.js')
  assert.match(main, /scope: localOwner \? 'client admin' : 'client'/)
})

test('the typed address gets the same env badge and key fingerprint as discovery', () => {
  const shell = read('../electron/shell.js')
  const pre = read('../electron/onboarding-preload.js')
  const ui = read('../electron/onboarding.js')
  const html = read('../electron/onboarding.html')
  assert.match(shell, /ob\.handle\('onboard:probe'/)
  assert.match(shell, /probeHub\(\{ ip: host/) // the same signature-verified probe discovery uses
  assert.match(shell, /'discover', 'probe',/) // handler removed on close
  assert.match(pre, /probe: call\('probe'\)/)
  assert.match(html, /id="url-hub"/)
  assert.match(ui, /S\.hubCard\(got\.hub\)/)
  assert.match(ui, /c\.badge/)
  assert.match(ui, /c\.fingerprint/)
})

test('Labs-only routes are not requested while Labs is off', () => {
  const cc = read('../src/components/CommandCenter.jsx')
  assert.match(cc, /labsOn \? api\('\/api\/study\/courses'\)/)
  assert.match(cc, /labsOn \? api\('\/api\/study\/cards'\)/)
  assert.match(read('../src/views/NeedsYouView.jsx'), /if \(!labsOn\)/)
  assert.match(read('../src/views/ConnectionsView.jsx'), /useApi\('\/api\/mcp', \{ poll: 6000, enabled: labsOn \}\)/)
})

test('the pairing client waits long enough for the hub\'s short delay after wrong codes', () => {
  assert.match(read('../oauth_client.py'), /oauth\/pair\/redeem"\):\s*\n\s*timeout = max\(timeout, 45\.0\)/)
})

test('a rate-limited identity probe (429) says wait and retry, not "update the hub", and sends no code', async () => {
  const h = { calls: 0 }
  h.server = http.createServer((req, res) => {
    req.on('data', () => {})
    req.on('end', () => {
      if (req.url === '/oauth/pair/redeem') h.calls += 1
      res.writeHead(429, { 'Content-Type': 'application/json', 'Retry-After': '10' }).end(JSON.stringify({ error: 'rate_limited' }))
    })
  })
  await new Promise((r) => h.server.listen(0, '127.0.0.1', r))
  try {
    const s = new OAuthSession({ hubUrl: `ws://127.0.0.1:${h.server.address().port}/ws`, deviceName: 'PC', store: memStore(), onPrompt() {}, openUrl() {} })
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB }), (e) => {
      assert.equal(e.code, 'identity_rate_limited')
      assert.match(e.message, /too quickly/)
      assert.match(e.message, /same code again/)
      assert.doesNotMatch(e.message, /update the hub|out of date/)
      return true
    })
    assert.equal(h.calls, 0)
  } finally {
    h.server.close()
  }
})
