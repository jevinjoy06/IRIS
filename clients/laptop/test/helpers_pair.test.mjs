// R4-03c: one code -> app + device agent + voice grants; the extras go only to the helpers' stdin.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import http from 'node:http'
import { EventEmitter } from 'node:events'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { OAuthSession } = require('../electron/oauth_core.js')
const { createCompanions } = require('../electron/lib/companions.js')
const { helperSpecs, startHelpers, safeHubUrl, WANT_HELPERS } = require('../electron/lib/helpers.js')

const HID = 'hub-aaaa-1111-bbbb'
const KEY = crypto.generateKeyPairSync('ed25519')
const PUB = KEY.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
const sign = (nonce, host, chan) => crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, host, chan].join('|')), KEY.privateKey).toString('base64url')
const AGENT_SECRET = 'irt_AGENT_SECRET_111'
const VOICE_SECRET = 'irt_VOICE_SECRET_222'

async function hub() {
  const h = { log: [], revoked: [] }
  h.server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => (body += c))
    req.on('end', () => {
      let json = {}
      try {
        json = JSON.parse(body || '{}')
      } catch {
        /* ignore */
      }
      h.log.push({ url: req.url, json })
      const send = (c, o) => res.writeHead(c, { 'Content-Type': 'application/json' }).end(JSON.stringify(o))
      if (req.url.startsWith('/api/hub-identity')) {
        const q = new URL(req.url, 'http://x').searchParams
        const sig2 = crypto.sign(null, Buffer.from(['iris-hub-key-v2', q.get('nonce'), req.headers.host, q.get('chan') || '', 'sas=1'].join('|')), KEY.privateKey).toString('base64url')
        return send(200, { hub_id: HID, pubkey: PUB, sas: 1, sig: sign(q.get('nonce'), req.headers.host, q.get('chan') || ''), sig2 })
      }
      if (req.url === '/oauth/revoke') {
        h.revoked.push(new URLSearchParams(body).get('token'))
        return send(200, {})
      }
      if (req.url === '/oauth/pair/redeem') {
        const also = {}
        for (const id of [].concat(json.also || [])) also[id] = { refresh_token: id === 'iris-agent' ? AGENT_SECRET : VOICE_SECRET, grant_id: id, proof_key: 'pk-' + id }
        return send(200, { access_token: 'iat1.A', refresh_token: 'irt_APP', expires_in: 900, grant_id: 'g1', proof_key: 'PK', hub_id: HID, also })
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
const sess = (h) => new OAuthSession({ hubUrl: h.url, deviceName: 'PC', store: memStore(), onPrompt() {}, openUrl() {} })

test('the code is redeemed once with an also list; the extra grants are handed out exactly once', async () => {
  const h = await hub()
  try {
    const s = sess(h)
    await s.pairWithCode('BCDF-GHJK', { expectKey: PUB, also: WANT_HELPERS })
    const redeems = h.log.filter((l) => l.url === '/oauth/pair/redeem')
    assert.equal(redeems.length, 1)
    assert.deepEqual(redeems[0].json.also, ['iris-agent', 'iris-voice'])
    const got = s.takeAlsoGrants()
    assert.equal(got['iris-agent'].refresh_token, AGENT_SECRET)
    assert.equal(got['iris-voice'].refresh_token, VOICE_SECRET)
    assert.deepEqual(s.takeAlsoGrants(), {}) // forgotten after the first take
    assert.equal(JSON.stringify(s.status()).includes(AGENT_SECRET), false)
  } finally {
    h.server.close()
  }
})

test('without also nothing extra is requested', async () => {
  const h = await hub()
  try {
    const s = sess(h)
    await s.pairWithCode('BCDF-GHJK', { expectKey: PUB })
    assert.equal('also' in h.log.find((l) => l.url === '/oauth/pair/redeem').json, false)
    assert.deepEqual(s.takeAlsoGrants(), {})
  } finally {
    h.server.close()
  }
})

for (const bad of [['iris-admin'], ['iris-edge'], ['iris-client'], ['iris-voice', 'iris-voice'], 'iris-voice', [{ x: 1 }], [null]]) {
  test(`an also list of ${JSON.stringify(bad)} is refused before any request is sent`, async () => {
    const h = await hub()
    try {
      await assert.rejects(() => sess(h).pairWithCode('BCDF-GHJK', { expectKey: PUB, also: bad }), (e) => e.code === 'bad_also')
      assert.equal(h.log.length, 0)
    } finally {
      h.server.close()
    }
  })
}

test('a hub that answers with a different id gets every grant revoked, extras included', async () => {
  const h = await hub()
  try {
    const s = sess(h)
    const orig = s.fetch
    s.fetch = async (url, init) => {
      const res = await orig(url, init)
      if (String(url).endsWith('/oauth/pair/redeem')) {
        const b = await res.json()
        return { status: res.status, json: async () => ({ ...b, hub_id: 'forged-0000' }) }
      }
      return res
    }
    await assert.rejects(() => s.pairWithCode('BCDF-GHJK', { expectKey: PUB, also: WANT_HELPERS }), (e) => e.code === 'hub_mismatch')
    assert.ok(h.revoked.includes(AGENT_SECRET) && h.revoked.includes(VOICE_SECRET) && h.revoked.includes('irt_APP'))
    assert.deepEqual(s.takeAlsoGrants(), {}) // nothing kept
  } finally {
    h.server.close()
  }
})

const P = { hubBundle: '/app/hub-bundle' }
test('helper specs: fixed argv, only the hub address, never a secret; missing pieces mean not installed', () => {
  const ok = helperSpecs({ P, python: '/py', hubUrl: 'ws://100.64.0.1:7865/ws', exists: () => true })
  assert.equal(ok.agent.available, true)
  assert.deepEqual(ok.voice.args, ['-m', 'voice', '--hub-url', 'ws://100.64.0.1:7865/ws'])
  assert.equal(helperSpecs({ P, python: null, hubUrl: 'ws://h:1/ws', exists: () => true }).voice.available, false)
  assert.equal(helperSpecs({ P, python: '/py', hubUrl: 'ws://h:1/ws', exists: () => false }).agent.available, false)
  for (const evil of ['javascript:alert(1)', 'file:///etc/passwd', 'http://x', '', 'nonsense']) {
    const s = helperSpecs({ P, python: '/py', hubUrl: evil, exists: () => true })
    assert.equal(s.agent.available, false, evil)
    assert.equal(s.agent.args.includes('--hub-url'), false)
  }
  assert.equal(safeHubUrl('wss://box.ts.net/ws'), 'wss://box.ts.net/ws')
})

function rig() {
  const calls = []
  const spawn = (cmd, args, opts) => {
    const child = new EventEmitter()
    const written = []
    child.stdin = Object.assign(new EventEmitter(), { end: (x) => written.push(String(x)) })
    child.kill = () => {}
    calls.push({ cmd, args, opts, written })
    return child
  }
  const c = createCompanions({ spawn, setTimer: () => ({}), clearTimer: () => {}, env: { PATH: '/bin', HUB_TOKEN: 'owner', IRIS_TOKEN: 'owner2' } })
  return { c, calls }
}

test('each helper receives only its own grant on stdin; app credential, argv and env stay clean', () => {
  const r = rig()
  const specs = helperSpecs({ P, python: '/py', hubUrl: 'ws://100.64.0.1:7865/ws', exists: () => true })
  const grants = { 'iris-agent': { refresh_token: AGENT_SECRET, grant_id: 'a' }, 'iris-voice': { refresh_token: VOICE_SECRET, grant_id: 'v' } }
  const names = startHelpers({ companions: r.c, grants, specs, hubId: HID, hubKey: PUB })
  assert.deepEqual(names, ['agent', 'voice'])
  const [agent, voice] = r.calls
  assert.equal(JSON.parse(agent.written[0]).refresh_token, AGENT_SECRET)
  assert.equal(JSON.parse(voice.written[0]).refresh_token, VOICE_SECRET)
  assert.equal(JSON.parse(voice.written[0]).hub_id, HID)
  assert.equal(agent.written[0].includes(VOICE_SECRET) || voice.written[0].includes(AGENT_SECRET) || voice.written[0].includes('irt_APP'), false)
  for (const c of r.calls) {
    assert.ok(c.args.includes('--token-stdin'))
    const blob = JSON.stringify([c.args, c.opts.env])
    assert.equal(blob.includes(AGENT_SECRET) || blob.includes(VOICE_SECRET) || blob.includes('owner'), false)
  }
})

test('a grant the hub did not return, or a malformed one, starts nothing', () => {
  const r = rig()
  const specs = helperSpecs({ P, python: '/py', hubUrl: 'ws://h:1/ws', exists: () => true })
  assert.deepEqual(startHelpers({ companions: r.c, grants: { 'iris-voice': { refresh_token: '' }, 'iris-agent': null, 'iris-admin': { refresh_token: 'x' } }, specs }), [])
  assert.deepEqual(startHelpers({ companions: r.c, grants: {}, specs }), [])
  assert.deepEqual(startHelpers({ companions: r.c, grants: null, specs }), [])
  assert.equal(r.calls.length, 0)
})

test('a helper that is not installed is reported, never spawned', () => {
  const r = rig()
  const specs = helperSpecs({ P, python: '/py', hubUrl: 'ws://h:1/ws', exists: () => false })
  startHelpers({ companions: r.c, grants: { 'iris-voice': { refresh_token: VOICE_SECRET } }, specs })
  assert.equal(r.calls.length, 0)
  assert.equal(r.c.states().voice.state, 'not_installed')
  assert.equal(r.c.holdsCredential('voice'), false)
})

test('the shell asks for the helper grants and hands them to the helpers, and main stops them on quit', async () => {
  const fs = await import('node:fs')
  const shell = fs.readFileSync(new URL('../electron/shell.js', import.meta.url), 'utf8')
  assert.match(shell, /also: WANT_HELPERS/)
  assert.match(shell, /session\.takeAlsoGrants\(\)/)
  assert.match(shell, /startHelpers\(/)
  const main = fs.readFileSync(new URL('../electron/main.js', import.meta.url), 'utf8')
  assert.match(main, /shell\.stopHelpers\(\)/)
})
