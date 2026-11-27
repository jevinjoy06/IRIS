// Live view pure logic: catalog -> CSP, tile layout, kind dispatch, wall reducer, intents, main-process guard. No network.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import path from 'node:path'
import {
  buildCsp, emptyWall, kindDispatch, layoutFor, originsFromCatalog, parseIntent, pickEntry, playable, wallReducer, youtubeCommand, frameSandbox, MAX_TILES,
} from '../src/lib/live.js'

const require = createRequire(import.meta.url)
const here = path.dirname(fileURLToPath(import.meta.url))
const { createLiveGuard, allowRequest } = require('../electron/lib/liveGuard.js')
const catalog = JSON.parse(fs.readFileSync(path.join(here, '../electron/lib/live_catalog.json'), 'utf8'))

const yt = (id, n = 'ISS') => ({ id, name: n, place: 'Orbit', region: 'Space', tags: ['iss'], kind: 'youtube-live', url: 'https://www.youtube.com/watch?v=ROboUHfPUrU', play_url: 'https://www.youtube-nocookie.com/embed/ROboUHfPUrU?controls=0' })
const hls = (id) => ({ id, name: id, place: 'x', region: 'y', tags: [], kind: 'hls', url: 'https://cdn.example.com/a/master.m3u8', play_url: 'https://cdn.example.com/a/master.m3u8' })

test('kind dispatch: known kinds only, the old page kind is gone', () => {
  assert.equal(kindDispatch(hls('a')), 'hls')
  assert.equal(kindDispatch(yt('b')), 'youtube')
  assert.equal(kindDispatch({ kind: 'embed' }), 'embed')
  for (const k of ['page', 'mjpeg', 'rtsp', '', undefined]) assert.equal(kindDispatch({ kind: k }), null)
  assert.equal(kindDispatch(null), null)
})

test('playable: https and the entry\'s own origin only', () => {
  assert.ok(playable(hls('a')) && playable(yt('b')))
  assert.ok(!playable({ ...hls('a'), url: 'http://cdn.example.com/a.m3u8', play_url: 'http://cdn.example.com/a.m3u8' }))
  assert.ok(!playable({ ...hls('a'), play_url: 'https://evil.example.net/a.m3u8' }))
  assert.ok(!playable({ ...hls('a'), url: 'https://10.0.0.5:8443/a.m3u8', play_url: 'https://10.0.0.5:8443/a.m3u8' }))
  assert.ok(!playable({ ...yt('b'), play_url: 'https://evil.example.net/embed/ROboUHfPUrU' }))
  assert.ok(!playable({ ...yt('b'), url: 'https://www.youtube.com/watch?v=bad' }))
})

test('layout: 1, 2 and 4 tiles', () => {
  assert.deepEqual(layoutFor(1), { cols: 1, rows: 1, slots: 1 })
  assert.deepEqual(layoutFor(2), { cols: 2, rows: 1, slots: 2 })
  assert.deepEqual(layoutFor(3), { cols: 2, rows: 2, slots: 4 })
  assert.deepEqual(layoutFor(4), { cols: 2, rows: 2, slots: 4 })
  assert.deepEqual(layoutFor(99), layoutFor(4))
})

test('CSP generated from the catalog: exact origins, no wildcards', () => {
  const o = originsFromCatalog(catalog.entries)
  assert.ok(o.frame.includes('https://www.youtube-nocookie.com'))
  assert.ok(o.media.includes('https://ntv1.akamaized.net'))
  const csp = buildCsp("default-src 'self'; media-src blob:; frame-src 'none'; img-src 'self' data:", o)
  assert.match(csp, /frame-src https:\/\/www\.youtube-nocookie\.com/)
  assert.match(csp, /media-src blob: https:\/\/ntv1\.akamaized\.net/)
  assert.ok(!/\*/.test(csp.match(/frame-src[^;]*/)[0]) && !/\*/.test(csp.match(/media-src[^;]*/)[0]))
  assert.equal((csp.match(/frame-src/g) || []).length, 1)
  assert.match(csp, /img-src 'self' data:/)
  assert.equal(buildCsp("default-src 'self'", { frame: [], media: [] }).includes("frame-src 'none'"), true)
})

test('CSP ignores unknown kinds, http and raw-IP entries', () => {
  const o = originsFromCatalog([{ kind: 'page', url: 'https://a.example.com/' }, hls('ok'), { kind: 'hls', url: 'http://x.example.com/a.m3u8' }, { kind: 'hls', url: 'https://1.2.3.4:81/a.m3u8' }])
  assert.deepEqual(o, { frame: [], media: ['https://cdn.example.com'] })
})

test('wall: open replaces, add fills up to four then drops the oldest, remove, close', () => {
  let w = wallReducer(emptyWall(), { type: 'open', entry: yt('a') })
  assert.equal(w.tiles.length, 1)
  w = wallReducer(w, { type: 'add', entry: hls('b') })
  assert.equal(w.tiles.length, 2)
  assert.equal(w.muted.b, true) // a wall starts muted
  w = wallReducer(w, { type: 'add', entry: hls('b') })
  assert.equal(w.tiles.length, 2)
  for (const id of ['c', 'd', 'e']) w = wallReducer(w, { type: 'add', entry: hls(id) })
  assert.equal(w.tiles.length, MAX_TILES)
  assert.deepEqual(w.tiles.map((t) => t.id), ['b', 'c', 'd', 'e'])
  w = wallReducer(w, { type: 'remove', id: 'c' })
  assert.equal(w.tiles.length, 3)
  assert.deepEqual(wallReducer(w, { type: 'close' }), emptyWall())
  assert.equal(wallReducer(emptyWall(), { type: 'open', entry: { ...hls('x'), url: 'http://a.b/c.m3u8', play_url: 'http://a.b/c.m3u8' } }).tiles.length, 0)
})

test('wall: next/prev cycle the focused tile through the catalog and skip tiles already shown', () => {
  const list = [hls('a'), hls('b'), hls('c')]
  let w = wallReducer(emptyWall(), { type: 'open', entry: list[0] })
  w = wallReducer(w, { type: 'cycle', dir: 'next', list })
  assert.equal(w.tiles[0].id, 'b')
  w = wallReducer(w, { type: 'cycle', dir: 'prev', list })
  assert.equal(w.tiles[0].id, 'a')
  w = wallReducer(w, { type: 'cycle', dir: 'prev', list })
  assert.equal(w.tiles[0].id, 'c')
  assert.deepEqual(wallReducer(emptyWall(), { type: 'cycle', dir: 'next', list }), emptyWall())
})

test('wall: toggle pause and mute per tile', () => {
  let w = wallReducer(emptyWall(), { type: 'open', entry: hls('a') })
  w = wallReducer(w, { type: 'toggle', what: 'pause', id: 'a' })
  assert.equal(w.paused.a, true)
  w = wallReducer(w, { type: 'toggle', what: 'mute', id: 'a' })
  assert.equal(w.muted.a, true)
  assert.equal(wallReducer(w, { type: 'toggle', what: 'pause', id: 'a' }).paused.a, false)
})

test('intents: show me / add to the wall / close / next', () => {
  assert.deepEqual(parseIntent('Show me Times Square live'), { action: 'open', query: 'times square live' })
  assert.deepEqual(parseIntent('pull up the ISS live feed'), { action: 'open', query: 'iss live feed' })
  assert.deepEqual(parseIntent('live cams in Tokyo'), { action: 'open', query: 'tokyo' })
  assert.deepEqual(parseIntent('add Tokyo to the wall'), { action: 'add', query: 'tokyo' })
  assert.deepEqual(parseIntent('close the live view'), { action: 'close' })
  assert.deepEqual(parseIntent('next cam'), { action: 'next' })
  assert.deepEqual(parseIntent('previous camera'), { action: 'prev' })
  assert.equal(parseIntent('show me my emails'), null)
  assert.equal(parseIntent('what is the weather'), null)
  assert.equal(parseIntent('x'.repeat(500)), null)
})

test('pickEntry needs every word to hit; unknown places give nothing', () => {
  const list = [yt('iss'), { ...hls('ts'), name: 'Times Square', place: 'New York', tags: ['nyc'] }]
  assert.equal(pickEntry('times square live', list).id, 'ts')
  assert.equal(pickEntry('nyc', list).id, 'ts')
  assert.equal(pickEntry('iss live feed', list).id, 'iss')
  assert.equal(pickEntry('atlantis', list), null)
})

test('frame sandbox is minimal and youtube commands target only known actions', () => {
  const s = frameSandbox().split(' ')
  assert.deepEqual(s.sort(), ['allow-same-origin', 'allow-scripts'])
  assert.equal(youtubeCommand('pause'), JSON.stringify({ event: 'command', func: 'pauseVideo', args: [] }))
  assert.equal(youtubeCommand('seekTo'), null)
})

// ---- main-process guard ----------------------------------------------------------------------------------------
const mkGuard = (extra = {}) => createLiveGuard({ catalog: { entries: [hls('a'), yt('b')] }, resolve: async () => [{ address: '93.184.216.34', family: 4 }], ...extra })

test('guard: only the app\'s own subframe/media requests to non-allowed origins are blocked', () => {
  const allowed = mkGuard().allowed()
  assert.ok(allowRequest({ resourceType: 'subFrame', url: 'https://www.youtube-nocookie.com/embed/x' }, allowed))
  assert.ok(!allowRequest({ resourceType: 'subFrame', url: 'https://evil.example.net/' }, allowed))
  assert.ok(!allowRequest({ resourceType: 'media', url: 'https://evil.example.net/v.mp4' }, allowed))
  assert.ok(allowRequest({ resourceType: 'subFrame', url: 'https://evil.example.net/', frameIsTop: false }, allowed)) // inside a provider frame
  assert.ok(allowRequest({ resourceType: 'xhr', url: 'https://hub.example.net/api' }, allowed)) // hub traffic is not touched
  assert.ok(allowRequest({ resourceType: 'media', url: 'blob:file:///abc' }, allowed))
})

test('guard: the proxy fetch is allow-listed, https only, and refuses off-origin redirects', async () => {
  const calls = []
  const body = new TextEncoder().encode('#EXTM3U').buffer
  const fetchImpl = async (url) => {
    calls.push(url)
    if (url.endsWith('/redir')) return { status: 302, ok: false, headers: new Map([['location', 'https://evil.example.net/x']]) }
    return { status: 200, ok: true, headers: new Map([['content-type', 'application/x-mpegURL']]), arrayBuffer: async () => body }
  }
  const g = mkGuard({ fetchImpl })
  assert.equal((await g.fetchProxy('https://cdn.example.com/a/master.m3u8')).ok, true)
  for (const bad of ['http://cdn.example.com/a.m3u8', 'https://evil.example.net/a.m3u8', 'https://user:pw@cdn.example.com/a', 'https://cdn.example.com:8443/a', 'file:///etc/passwd', 'https://www.youtube-nocookie.com/embed/x']) {
    assert.equal((await g.fetchProxy(bad)).ok, false, bad)
  }
  assert.equal((await g.fetchProxy('https://cdn.example.com/redir')).ok, false)
  assert.ok(!calls.some((u) => u.includes('evil')))
})

test('guard: an owner host needs the native confirmation, and a refusal changes nothing', async () => {
  const saved = []
  let answer = false
  const g = mkGuard({ confirmDialog: async () => answer, saveOwnerHosts: (h) => saved.push(h) })
  assert.equal((await g.confirmHost('cams.mytown.gov')).ok, false)
  assert.ok(!g.allowed().has('https://cams.mytown.gov'))
  answer = true
  assert.equal((await g.confirmHost('cams.mytown.gov')).ok, true)
  assert.ok(g.allowed().has('https://cams.mytown.gov') && g.hlsAllowed().has('https://cams.mytown.gov'))
  assert.deepEqual(saved, [['cams.mytown.gov']])
  for (const bad of ['', '10.0.0.5', 'a b.com', 'x'.repeat(300), 'nodots']) assert.equal((await g.confirmHost(bad)).ok, false, bad)
})

test('guard: live-active flag has no timeout; it clears on close or when its sender goes (R4-F L8)', () => {
  let t = 1000
  const g = mkGuard({ now: () => t })
  assert.equal(g.isActive(), false)
  g.setActive(true, 7)
  t += 91000
  assert.equal(g.isActive(), true)
  g.ownerGone(7) // renderer crashed or closed: the tile is gone with it
  assert.equal(g.isActive(), false)
  g.setActive(true, 7)
  g.setActive(false, 7)
  assert.equal(g.isActive(), false)
})

test('lookhere refuses while a live tile is on screen, before any window is listed', async () => {
  const { createLookHere } = require('../electron/lib/lookhere.js')
  let listed = 0
  const events = []
  const lh = createLookHere({
    globalShortcut: {}, desktopCapturer: { getSources: async () => { listed += 1; return [] } },
    onEvent: (e) => events.push(e), liveActive: () => true,
  })
  const ev = await lh.look()
  assert.equal(ev.state, 'refused')
  assert.equal(listed, 0)
})

test('the shipped catalog copy matches hub/livecams/catalog.json and the page CSP is built from it', () => {
  const hubCat = fs.readFileSync(path.join(here, '../../../hub/livecams/catalog.json'), 'utf8')
  assert.equal(fs.readFileSync(path.join(here, '../electron/lib/live_catalog.json'), 'utf8'), hubCat, 'run: node tools/sync-live-catalog.mjs')
  assert.ok(catalog.entries.length >= 20)
  const html = fs.readFileSync(path.join(here, '../index.html'), 'utf8')
  const base = html.match(/Content-Security-Policy" content="([^"]*)"/)[1]
  const csp = buildCsp(base, originsFromCatalog(catalog.entries))
  for (const e of catalog.entries) assert.ok(csp.includes(e.kind === 'hls' ? `media-src blob: ${csp.match(/media-src blob: ([^;]*)/)[1]}` : 'frame-src'))
})

test('guard: a redirect loop on the same origin is cut off', async () => {
  let n = 0
  const fetchImpl = async () => { n += 1; return { status: 302, ok: false, headers: new Map([['location', 'https://cdn.example.com/again']]) } }
  const g = mkGuard({ fetchImpl })
  const r = await g.fetchProxy('https://cdn.example.com/start')
  assert.equal(r.ok, false)
  assert.ok(n <= 5, `stopped after ${n} fetches`)
})
