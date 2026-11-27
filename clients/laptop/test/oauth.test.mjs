// Electron main-process OAuth device flow (electron/oauth_core.js) against a fake hub.
import test from 'node:test'
import assert from 'node:assert/strict'
import http from 'node:http'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { OAuthSession, OAuthError, httpBase } = require('../electron/oauth_core.js')

const DEVICE = 'urn:ietf:params:oauth:grant-type:device_code'

function fakeHub() {
  const h = {
    pending: 2,
    slowDown: true,
    deny: false,
    n: 0,
    codes: 0,
    valid: new Set(),
    used: new Set(),
    revoked: false,
    log: [],
  }
  const tokens = () => {
    h.n += 1
    const rt = `irt_${h.n}`
    h.valid.add(rt)
    return { access_token: `iat1.${h.n}`, refresh_token: rt, expires_in: 900, grant_id: 'g1', token_type: 'Bearer' }
  }
  h.server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => (body += c))
    req.on('end', () => {
      const form = Object.fromEntries(new URLSearchParams(body))
      h.log.push([req.url, form])
      const send = (code, obj) => res.writeHead(code, { 'Content-Type': 'application/json' }).end(JSON.stringify(obj))
      if (req.url === '/oauth/device_authorization') {
        h.codes += 1
        return send(200, { device_code: `idc_${h.codes}`, user_code: 'BCDF-GHJK', interval: 5, expires_in: 600, verification_uri: `http://127.0.0.1:${h.port}/oauth/device`, verification_uri_complete: `http://127.0.0.1:${h.port}/oauth/device?user_code=BCDF-GHJK` })
      }
      if (req.url === '/oauth/revoke') {
        h.revoked = true
        return send(200, {})
      }
      if (form.grant_type === DEVICE) {
        if (h.deny) return send(400, { error: 'access_denied' })
        if (h.slowDown) {
          h.slowDown = false
          return send(400, { error: 'slow_down', interval: 10 })
        }
        if (h.pending > 0) {
          h.pending -= 1
          return send(400, { error: 'authorization_pending' })
        }
        return send(200, tokens())
      }
      const rt = form.refresh_token
      if (h.revoked || h.used.has(rt) || !h.valid.has(rt)) {
        if (h.used.has(rt)) h.revoked = true // reuse detection
        return send(400, { error: 'invalid_grant' })
      }
      h.used.add(rt)
      return send(200, tokens())
    })
  })
  return new Promise((resolve) =>
    h.server.listen(0, '127.0.0.1', () => {
      h.port = h.server.address().port
      h.url = `ws://127.0.0.1:${h.port}/ws`
      resolve(h)
    })
  )
}

function memStore() {
  let data = null
  return { load: () => data, save: (d) => (data = JSON.parse(JSON.stringify(d))), clear: () => (data = null), peek: () => data }
}

function session(h, over = {}) {
  const clock = { t: 1_000_000 }
  const prompts = []
  const opened = []
  const sleeps = []
  const s = new OAuthSession({
    hubUrl: h.url,
    deviceName: 'Test app',
    store: over.store || memStore(),
    now: () => clock.t,
    sleep: async (ms) => sleeps.push(ms),
    onPrompt: (p) => prompts.push(p),
    openUrl: (u) => opened.push(u),
  })
  return { s, clock, prompts, opened, sleeps }
}

test('httpBase maps ws/wss to http/https', () => {
  assert.equal(httpBase('ws://100.1.2.3:7865/ws'), 'http://100.1.2.3:7865')
  assert.equal(httpBase('wss://hub.example/ws'), 'https://hub.example')
})

test('device flow: prompt, open browser, honour slow_down, store only the refresh token', async () => {
  const h = await fakeHub()
  try {
    const { s, prompts, opened, sleeps } = session(h)
    const tok = await s.getAccessToken()
    assert.equal(tok, 'iat1.1')
    assert.equal(prompts[0].userCode, 'BCDF-GHJK')
    assert.match(prompts[0].verificationUri, /\/oauth\/device$/)
    assert.equal(prompts.at(-1), null, 'prompt is cleared after approval')
    assert.match(opened[0], /user_code=BCDF-GHJK/)
    assert.equal(sleeps[0], 5000)
    assert.ok(sleeps.includes(10000), 'slow_down raised the interval')
    const saved = s.store.load()
    assert.equal(saved.refresh_token, 'irt_1')
    assert.equal(saved.access_token, undefined)
    const first = h.log[0][1]
    assert.equal(first.client_id, 'iris-client')
    assert.equal(first.scope, 'client admin')
  } finally {
    h.server.close()
  }
})

test('access token is cached, then rotated before expiry with the new refresh token persisted', async () => {
  const h = await fakeHub()
  try {
    const { s, clock } = session(h)
    assert.equal(await s.getAccessToken(), 'iat1.1')
    assert.equal(await s.getAccessToken(), 'iat1.1')
    assert.equal(h.log.filter(([u]) => u === '/oauth/token').length, 4)
    clock.t += 900_000 - 30_000
    assert.equal(await s.getAccessToken(), 'iat1.2')
    assert.equal(s.store.load().refresh_token, 'irt_2')
  } finally {
    h.server.close()
  }
})

test('concurrent callers share one refresh (a double refresh would trip reuse detection)', async () => {
  const h = await fakeHub()
  try {
    const { s, clock } = session(h)
    await s.getAccessToken()
    clock.t += 2_000_000
    const got = await Promise.all(Array.from({ length: 6 }, () => s.getAccessToken()))
    assert.equal(new Set(got).size, 1)
    assert.equal(h.revoked, false)
    assert.equal(h.log.filter(([, f]) => f.grant_type === 'refresh_token').length, 1)
  } finally {
    h.server.close()
  }
})

test('a new process resumes from the stored credential without pairing', async () => {
  const h = await fakeHub()
  try {
    const store = memStore()
    await session(h, { store }).s.getAccessToken()
    const b = session(h, { store })
    assert.equal(b.s.hasCredential(), true)
    assert.equal(await b.s.getAccessToken(), 'iat1.2')
    assert.equal(b.prompts.length, 0)
    assert.equal(h.codes, 1)
  } finally {
    h.server.close()
  }
})

test('a revoked grant clears the credential and pairs again', async () => {
  const h = await fakeHub()
  try {
    const { s, clock, prompts } = session(h)
    await s.getAccessToken()
    h.revoked = true
    const orig = h.server.listeners('request')[0]
    h.server.removeAllListeners('request')
    h.server.on('request', (req, res) => {
      if (req.url === '/oauth/device_authorization') h.revoked = false // owner re-approves
      orig(req, res)
    })
    clock.t += 2_000_000
    h.pending = 0
    assert.match(await s.getAccessToken(), /^iat1\./)
    assert.equal(h.codes, 2)
    assert.ok(prompts.some((p) => p && p.userCode))
  } finally {
    h.server.close()
  }
})

test('denied pairing rejects and keeps nothing', async () => {
  const h = await fakeHub()
  try {
    h.deny = true
    const { s } = session(h)
    await assert.rejects(s.getAccessToken(), (e) => e instanceof OAuthError && /denied/.test(e.message))
    assert.equal(s.store.load(), null)
    assert.equal(s.status().pairing, false)
  } finally {
    h.server.close()
  }
})

test('an unreachable hub keeps the stored credential (no pairing storm)', async () => {
  const store = memStore()
  store.save({ refresh_token: 'irt_keep' })
  const s = new OAuthSession({ hubUrl: 'ws://127.0.0.1:9/ws', store, fetchImpl: async () => { throw new Error('ECONNREFUSED') } })
  await assert.rejects(s.getAccessToken(), /cannot reach/)
  assert.equal(store.peek().refresh_token, 'irt_keep')
})

test('logout revokes at the hub and forgets locally', async () => {
  const h = await fakeHub()
  try {
    const { s } = session(h)
    await s.getAccessToken()
    await s.logout()
    assert.equal(h.revoked, true)
    assert.equal(s.store.load(), null)
  } finally {
    h.server.close()
  }
})

test('status() exposes the per-device proof key and grant id saved at pairing', () => {
  const saved = { refresh_token: 'irt_x', grant_id: 'g1', proof_key: 'PK' }
  const s = new OAuthSession({ hubUrl: 'ws://h:1/ws', store: { load: () => saved, save() {}, clear() {} } })
  assert.deepEqual([s.status().grantId, s.status().proofKey], ['g1', 'PK'])
  s._take({ refresh_token: 'r', grant_id: 'g2', proof_key: 'P2', access_token: 'a', expires_in: 900 })
})

test('old hub without /oauth routes gives a clear message, not a bare 404', async () => {
  const srv = http.createServer((req, res) => res.writeHead(404).end('{}'))
  await new Promise((r) => srv.listen(0, '127.0.0.1', r))
  const store = { load: () => null, save() {}, clear() {} }
  const s = new OAuthSession({ hubUrl: `ws://127.0.0.1:${srv.address().port}/ws`, deviceName: 't', store, onPrompt() {}, openUrl() {} })
  await assert.rejects(() => s.getAccessToken(), /does not support OAuth pairing yet/)
  srv.close()
})
