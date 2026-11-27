// R4-F L7/L8: live fetch refuses names that resolve to private space (pinning the checked IP), blocks wildcard-IP DNS
// suffixes, names the requester in the confirm dialog, and every live IPC handler checks the sender frame.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const require = createRequire(import.meta.url)
const here = path.dirname(fileURLToPath(import.meta.url))
const { createLiveGuard, isBlockedAddress, blockedHostname } = require('../electron/lib/liveGuard.js')

const catalog = { entries: [{ kind: 'hls', url: 'https://cdn.example.com/a/master.m3u8' }] }
const okRes = { status: 200, ok: true, headers: { get: () => '' }, arrayBuffer: async () => new ArrayBuffer(2) }

test('address classifier: private, loopback, link-local, CGNAT, mapped and NAT64 all blocked', () => {
  const blocked = ['127.0.0.1', '10.1.2.3', '172.16.0.1', '172.31.255.255', '192.168.1.1', '169.254.169.254', '100.64.0.1', '100.127.255.255',
    '0.0.0.0', '224.0.0.1', '255.255.255.255', '198.18.0.1', '::1', '::', 'fe80::1', 'fc00::1', 'fd12:3456::1', 'ff02::1',
    '::ffff:127.0.0.1', '::ffff:7f00:1', '::ffff:10.0.0.5', '64:ff9b::7f00:1', '64:ff9b::10.0.0.1', '2002:7f00:1::', '::127.0.0.1', 'not-an-ip', '']
  for (const a of blocked) assert.equal(isBlockedAddress(a), true, a)
  for (const a of ['93.184.216.34', '8.8.8.8', '100.63.255.255', '100.128.0.1', '172.32.0.1', '2606:4700:4700::1111', '64:ff9b::808:808', '::ffff:8.8.8.8'])
    assert.equal(isBlockedAddress(a), false, a)
})

test('wildcard-IP DNS and LAN suffixes are blocked by name', () => {
  for (const h of ['127.0.0.1.nip.io', 'a.sslip.io', 'localtest.me', 'x.localtest.me', 'nas.lan', 'p.home.arpa', 'a.internal', 'c.local', 'host.localhost'])
    assert.equal(blockedHostname(h), true, h)
  assert.equal(blockedHostname('cdn.example.com'), false)
})

test('confirmHost refuses a blocked suffix without even showing the dialog', async () => {
  let asked = 0
  const g = createLiveGuard({ catalog, confirmDialog: async () => { asked++; return true } })
  assert.equal((await g.confirmHost('127.0.0.1.nip.io', 'Cam')).ok, false)
  assert.equal(asked, 0)
})

test('dialog names the requester; control characters are stripped and length capped', async () => {
  const seen = []
  const g = createLiveGuard({ catalog, confirmDialog: async (host, who) => { seen.push([host, who]); return false } })
  await g.confirmHost('cams.example.org', 'Harbour\ncam\u0000' + 'x'.repeat(200))
  assert.equal(seen[0][0], 'cams.example.org')
  assert.ok(seen[0][1].startsWith('Harbour cam') && seen[0][1].length <= 64 && !/[\u0000-\u001f]/.test(seen[0][1]))
  await g.confirmHost('cams2.example.org')
  assert.equal(seen[1][1], 'an unnamed page request')
})

test('fetchProxy: confirmed host resolving to loopback is refused, and no request is made', async () => {
  let calls = 0
  const g = createLiveGuard({
    catalog, confirmDialog: async () => true, fetchImpl: async () => { calls++; return okRes },
    resolve: async () => [{ address: '127.0.0.1', family: 4 }],
  })
  assert.equal((await g.confirmHost('cams.evil-host.org', 'x')).ok, true)
  const r = await g.fetchProxy('https://cams.evil-host.org/a.m3u8')
  assert.equal(r.ok, false)
  assert.match(r.error, /private|resolv/)
  assert.equal(calls, 0)
})

test('fetchProxy: any private answer among several refuses (rebinding set), a public one is pinned', async () => {
  const pins = []
  const answers = { v: [{ address: '93.184.216.34', family: 4 }, { address: '10.0.0.5', family: 4 }] }
  const g = createLiveGuard({
    catalog, fetchImpl: async (u, o) => { pins.push(o.pin); return okRes }, resolve: async () => answers.v,
  })
  assert.equal((await g.fetchProxy('https://cdn.example.com/a/m.m3u8')).ok, false)
  answers.v = [{ address: '93.184.216.34', family: 4 }]
  const r = await g.fetchProxy('https://cdn.example.com/a/m.m3u8')
  assert.equal(r.ok, true)
  assert.deepEqual(pins, [{ address: '93.184.216.34', family: 4 }])  // connect to exactly the address that was checked
})

test('fetchProxy: resolver failure fails closed', async () => {
  const g = createLiveGuard({ catalog, fetchImpl: async () => okRes, resolve: async () => { throw new Error('ENOTFOUND') } })
  assert.equal((await g.fetchProxy('https://cdn.example.com/a/m.m3u8')).ok, false)
})

test('R4-F L8: live view state is owned by the device that opened the tile', () => {
  const g = createLiveGuard({ catalog })
  g.setActive(true, 'dev-A')
  assert.equal(g.isActive(), true)
  g.setActive(false, 'dev-B')          // another sender cannot clear it
  assert.equal(g.isActive(), true)
  g.setActive(true, 'dev-B')           // nor take it over
  g.setActive(false, 'dev-A')
  assert.equal(g.isActive(), true)     // B's own claim is separate and still stands
  g.setActive(false, 'dev-B')
  assert.equal(g.isActive(), false)
})

test('R4-F L8: heartbeat lapse does not clear a tile; only close or owner disconnect does', () => {
  let t = 1000
  const g = createLiveGuard({ catalog, now: () => t })
  g.setActive(true, 'dev-A')
  t += 10 * 60 * 1000
  assert.equal(g.isActive(), true)
  g.ownerGone('dev-B')
  assert.equal(g.isActive(), true)
  g.ownerGone('dev-A')
  assert.equal(g.isActive(), false)
})

test('main.js: live IPC handlers go through the sender-validating guard', () => {
  const src = fs.readFileSync(path.join(here, '../electron/main.js'), 'latin1')
  for (const ch of ['iris:live-fetch', 'iris:live-confirm-host', 'iris:live-active'])
    assert.match(src, new RegExp(String.raw`mainIpc\.(handle|on)\(.` + ch), ch)
  assert.ok(!/\bipcMain\.(handle|on)\('iris:live-/.test(src))
})

test('R4-F L8: active changes are mirrored once per transition (file flag for the screenshot helper)', () => {
  const seen = []
  const g = createLiveGuard({ catalog, onActiveChange: (v) => seen.push(v) })
  g.setActive(true, 1)
  g.setActive(true, 2)
  g.setActive(false, 1)
  assert.deepEqual(seen, [true])
  g.ownerGone(2)
  assert.deepEqual(seen, [true, false])
})
