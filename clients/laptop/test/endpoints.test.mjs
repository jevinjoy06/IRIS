import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { urlsFromConfig, checkPolicy, choose, httpProbeFactory, identityProof, LEGACY_DEFAULT } from '../src/lib/endpoints.js'

// Same fixture as tests/test_endpoints.py: both implementations must agree.
const FIXTURE = new URL('../../../tests/fixtures/endpoints.json', import.meta.url)
const CASES = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cases

for (const c of CASES) {
  test(`fixture: ${c.name}`, async () => {
    const calls = []
    const probe = async (url) => {
      calls.push(url)
      return c.probes[url] ?? null
    }
    const { url, refused } = await choose(c.config, probe, c.config.sticky)
    assert.equal(url, c.expect.url)
    assert.deepEqual(refused, c.expect.refused)
    for (const [u, why] of Object.entries(refused)) {
      if (why !== 'hub_id_mismatch') assert.ok(!calls.includes(u), `probed refused rung ${u}`)
    }
  })
}

test('legacy hub_url / hubUrl still works', async () => {
  assert.deepEqual(urlsFromConfig({ hub_url: 'ws://localhost:7865/ws' }), ['ws://localhost:7865/ws'])
  assert.deepEqual(urlsFromConfig({ hubUrl: 'ws://100.64.1.5:7865/ws' }), ['ws://100.64.1.5:7865/ws'])
  assert.deepEqual(urlsFromConfig({}), [LEGACY_DEFAULT])
  const ok = async () => ({ ok: true, auth: true, hub_id: null })
  assert.equal((await choose({ hub_url: 'ws://localhost:7865/ws' }, ok)).url, 'ws://localhost:7865/ws')
  assert.deepEqual(await choose({ hub_url: 'ws://8.8.8.8:7865/ws' }, ok), {
    url: null,
    refused: { 'ws://8.8.8.8:7865/ws': 'public_host' },
  })
})

test('hub_urls wins over hub_url', () => {
  assert.deepEqual(urlsFromConfig({ hub_urls: ['ws://100.64.1.5:7865/ws'], hub_url: 'ws://x/ws' }), ['ws://100.64.1.5:7865/ws'])
})

test('checkPolicy: ipv6 and odd hosts', () => {
  assert.equal(checkPolicy('ws://[::1]:7865/ws', {}), 'not_hub')
  assert.equal(checkPolicy('ws://[::1]:7865/ws', { isHub: true }), null)
  assert.equal(checkPolicy('ws://[fd7a:115c:a1e0::1]:7865/ws', {}), null)
  assert.equal(checkPolicy('ws://[2001:db8::1]:7865/ws', {}), 'public_host')
  assert.equal(checkPolicy('not a url', {}), 'bad_scheme')
  assert.equal(checkPolicy('ws://100.128.0.1:7865/ws', {}), 'public_host') // just outside 100.64.0.0/10
})

// A fake hub: signs the identity challenge with `signWith` (the real token for a genuine hub).
const fakeHub = (signWith, { okHosts = ['100.64.1.5'], seen = [] } = {}) => async (u, opts = {}) => {
  seen.push({ u, auth: opts.headers?.Authorization, redirect: opts.redirect })
  if (!okHosts.some((h) => u.includes(h))) return { ok: false, status: 503 }
  if (u.includes('/api/hub-identity')) {
    const q = new URL(u)
    const nonce = q.searchParams.get('nonce')
    const host = q.host
    return { ok: true, status: 200, json: async () => ({ hub_id: 'H1', proof: await identityProof(signWith, nonce, 'H1', host, q.searchParams.get('chan') || '') }) }
  }
  return { ok: true, status: 200, json: async () => ({}) }
}

test('httpProbeFactory: identity proven first, token only on /api/devices, redirects refused', async () => {
  const seen = []
  const probe = httpProbeFactory('SECRET', { fetch: fakeHub('SECRET', { seen }) })
  const r = await probe('ws://100.64.1.5:7865/ws')
  assert.equal(r.hub_id, 'H1')
  assert.equal(r.auth, true)
  assert.ok(seen[0].u.includes('/api/hub-identity?chan=probe&nonce='))
  assert.equal(seen[0].auth, undefined)
  assert.equal(seen[1].auth, 'Bearer SECRET')
  assert.ok(seen.every((s) => s.redirect === 'error'), 'never follow redirects')
  seen.length = 0
  assert.equal(await probe('ws://100.64.1.6:7865/ws'), null)
  assert.ok(seen.every((s) => s.auth === undefined), 'no token sent when the hub does not answer')
  // end to end: choose() never calls the probe for a public rung
  seen.length = 0
  const res = await choose({ hub_urls: ['ws://8.8.8.8:7865/ws'], hub_id: 'H1' }, probe)
  assert.equal(res.url, null)
  assert.equal(seen.length, 0)
})

test('httpProbeFactory: an imposter echoing the hub_id never receives the token (M2)', async () => {
  const seen = []
  const probe = httpProbeFactory('SECRET', { fetch: fakeHub('WRONG-KEY', { seen }) })
  assert.equal(await probe('ws://100.64.1.5:7865/ws'), null)
  assert.ok(seen.every((s) => s.auth === undefined))
})

test('httpProbeFactory: 401 on /api/devices means the rung does not pass', async () => {
  const hub = fakeHub('bad')
  const f = async (u, o) => (u.includes('/api/devices') ? { ok: false, status: 401 } : hub(u, o))
  assert.equal(await httpProbeFactory('bad', { fetch: f })('ws://100.64.1.5:7865/ws'), null)
})

test('httpProbeFactory: a redirect (fetch rejects under redirect:error) is a failed rung (M1)', async () => {
  const f = async () => {
    throw new TypeError('redirect mode is set to error')
  }
  assert.equal(await httpProbeFactory('SECRET', { fetch: f })('ws://100.64.1.5:7865/ws'), null)
})

test('L3: a hub_urls ladder without a pin is refused and never probed', async () => {
  let calls = 0
  const res = await choose({ hub_urls: ['ws://100.64.1.5:7865/ws'], hub_id: '' }, async () => (calls++, { ok: true, auth: true, hub_id: 'x' }))
  assert.deepEqual(res, { url: null, refused: { 'ws://100.64.1.5:7865/ws': 'no_hub_id' } })
  assert.equal(calls, 0)
  const miss = await choose({ hub_urls: ['ws://100.64.1.5:7865/ws'], hub_id: 'H1' }, async () => ({ ok: true, auth: true }))
  assert.equal(miss.url, null)
})

test('L4: legacy hub_url keeps private and Tailscale hosts, refuses public', async () => {
  const ok = async () => ({ ok: true, auth: true })
  for (const u of ['ws://192.168.1.9:7865/ws', 'ws://100.64.1.5:7865/ws', 'ws://localhost:7865/ws']) {
    assert.equal((await choose({ hub_url: u }, ok)).url, u)
  }
  assert.equal((await choose({ hub_url: 'ws://example.com/ws' }, ok)).url, null)
})

test('L5: shared private-range fixture agrees with Python', () => {
  const rows = JSON.parse(fs.readFileSync(new URL('../../../tests/fixtures/private_ranges.json', import.meta.url), 'utf8')).rows
  for (const r of rows) {
    assert.equal(checkPolicy(`ws://${r.host}:7865/ws`, { allowLan: true, lanSubnets: ['0.0.0.0/0', '::/0'] }), r.policy, r.host)
  }
  assert.equal(checkPolicy('ws://10.0.0.5:7865/ws', { allowLan: true, lanSubnets: ['garbage'] }), 'lan_subnet')
})

test('probes run in parallel', async () => {
  let active = 0
  let peak = 0
  const probe = async () => {
    active++
    peak = Math.max(peak, active)
    await new Promise((r) => setTimeout(r, 20))
    active--
    return null
  }
  await choose({ hub_urls: ['ws://100.64.1.5:7865/ws', 'ws://100.64.1.6:7865/ws', 'ws://a.ts.net:7865/ws'], hub_id: 'H1' }, probe)
  assert.equal(peak, 3)
})

test('identityProof matches the Python/hub vector', async () => {
  assert.equal(await identityProof('tok', 'abcdef0123456789', 'H1'), 'cedc51b62f27866973f22c1084a73ae16838dcd4d024e8451bc61552009e9c14')
})

test('L4: legacy LAN hostnames ok, public DNS refused; ladder rungs still strict', () => {
  for (const h of ['hubbox', 'hub.local']) assert.equal(checkPolicy(`ws://${h}:7865/ws`, { legacy: true }), null)
  assert.equal(checkPolicy('ws://example.com/ws', { legacy: true }), 'public_host')
  assert.equal(checkPolicy('ws://hubbox:7865/ws', {}), 'public_host')
})

test('OAuth device: challenge keyed on its own proof key with kid; the owner-token signature is refused', async () => {
  const seen = []
  const dev = { key: 'DEVKEY', keyId: 'abcdef0123456789' }
  const good = httpProbeFactory('iat1.access', { fetch: fakeHub('DEVKEY', { seen }), proof: dev })
  const r = await good('ws://100.64.1.5:7865/ws')
  assert.equal(r.hub_id, 'H1')
  assert.ok(seen[0].u.includes(`&kid=${dev.keyId}`) && seen[0].auth === undefined)
  assert.equal(seen[1].auth, 'Bearer iat1.access')
  seen.length = 0
  const bad = httpProbeFactory('iat1.access', { fetch: fakeHub('owner-token', { seen }), proof: dev })
  assert.equal(await bad('ws://100.64.1.5:7865/ws'), null)
  assert.ok(seen.every((s) => s.auth === undefined))
})

test('missing hub_id in the challenge reply fails the rung', async () => {
  const f = async (u) =>
    u.includes('/api/hub-identity') ? { ok: true, status: 200, json: async () => ({ proof: 'x' }) } : { ok: true, status: 200, json: async () => ({}) }
  assert.equal(await httpProbeFactory('T', { fetch: f })('ws://100.64.1.5:7865/ws'), null)
})

test('R4-F L4: proof relayed from another origin or without the channel label is refused', async () => {
  const relay = async (u) => {
    if (!u.includes('/api/hub-identity')) return { ok: true, status: 200, json: async () => ({}) }
    const nonce = new URL(u).searchParams.get('nonce')
    // an imposter that relays the real hub's answer: bound to the real hub's host, not the one dialed
    return { ok: true, status: 200, json: async () => ({ hub_id: 'H1', proof: await identityProof('T', nonce, 'H1', 'real.ts.net', 'probe') }) }
  }
  assert.equal(await httpProbeFactory('T', { fetch: relay })('ws://100.64.1.5:7865/ws'), null)
  const stripped = async (u) => {
    if (!u.includes('/api/hub-identity')) return { ok: true, status: 200, json: async () => ({}) }
    const nonce = new URL(u).searchParams.get('nonce')
    return { ok: true, status: 200, json: async () => ({ hub_id: 'H1', proof: await identityProof('T', nonce, 'H1') }) }
  }
  assert.equal(await httpProbeFactory('T', { fetch: stripped })('ws://100.64.1.5:7865/ws'), null)
})
