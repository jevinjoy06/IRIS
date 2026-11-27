// Installable PWA: icon set, manifest, and the service worker's cache rules (security-sensitive: the worker
// must cache ONLY static shell assets, never API/WS traffic or anything carrying the hub token).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import vm from 'node:vm'
import { createRequire } from 'node:module'
import { pathToFileURL, fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const require = createRequire(import.meta.url)
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')
const pngSize = (file) => {
  const b = fs.readFileSync(file)
  assert.equal(b.subarray(1, 4).toString(), 'PNG')
  return [b.readUInt32BE(16), b.readUInt32BE(20), b[25]] // w, h, color type
}

// ---- icons + manifest ------------------------------------------------------------------------------------
test('icon generator is deterministic and the committed icons match it', () => {
  const { generate, ICONS } = require(path.join(ROOT, 'tools/make-pwa-icons.js'))
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'iris-icons-'))
  generate(dir)
  for (const name of Object.keys(ICONS)) {
    assert.ok(fs.readFileSync(path.join(dir, name)).equals(fs.readFileSync(path.join(ROOT, 'public/icons', name))), `${name} is stale: rerun node tools/make-pwa-icons.js`)
  }
})

test('manifest is installable: id, scope, 192/512 any, 512 maskable, real PNGs of the stated size', () => {
  const m = JSON.parse(read('public/manifest.webmanifest'))
  for (const k of ['id', 'name', 'short_name', 'start_url', 'scope', 'lang', 'description']) assert.ok(m[k], `manifest.${k}`)
  assert.equal(m.display, 'standalone')
  assert.match(m.background_color, /^#[0-9a-f]{6}$/i)
  assert.match(m.theme_color, /^#[0-9a-f]{6}$/i)
  const has = (sizes, purpose) => m.icons.find((i) => i.sizes === sizes && i.type === 'image/png' && (i.purpose || 'any') === purpose)
  assert.ok(has('192x192', 'any'))
  assert.ok(has('512x512', 'any'))
  assert.ok(has('512x512', 'maskable'))
  for (const i of m.icons) {
    const [w, h] = pngSize(path.join(ROOT, 'public', i.src))
    assert.equal(`${w}x${h}`, i.sizes, i.src)
  }
})

test('maskable and apple-touch icons are opaque (no transparent corners); index.html links apple-touch', () => {
  assert.equal(pngSize(path.join(ROOT, 'public/icons/maskable-512.png'))[2], 6)
  const [w, h] = pngSize(path.join(ROOT, 'public/icons/apple-touch-icon.png'))
  assert.deepEqual([w, h], [180, 180])
  const { renderOrb } = require(path.join(ROOT, 'tools/make-icons.js'))
  for (const opts of [{ bg: [6, 7, 11], radius: 0.27 }, { bg: [6, 7, 11], radius: 0.32 }]) {
    const px = renderOrb(64, opts)
    for (const [x, y] of [[0, 0], [63, 0], [0, 63], [63, 63]]) assert.equal(px[(y * 64 + x) * 4 + 3], 255)
  }
  assert.match(read('index.html'), /<link rel="apple-touch-icon"[^>]*icons\/apple-touch-icon\.png/)
})

test('CSP allows only same-origin workers; registration is skipped where it cannot work', async () => {
  const { buildPageCsp } = (await import('node:module')).createRequire(import.meta.url)('../electron/lib/csp.js')
  assert.match(buildPageCsp(), /worker-src 'self'/)
  assert.match(read('index.html'), /worker-src 'self'/)
  const { shouldRegister } = await import(pathToFileURL(path.join(ROOT, 'src/lib/pwa.js')).href)
  const ok = { hasSW: true, secure: true, electron: false, protocol: 'https:' }
  assert.equal(shouldRegister(ok), true)
  assert.equal(shouldRegister({ ...ok, hasSW: false }), false)
  assert.equal(shouldRegister({ ...ok, secure: false }), false, 'plain http on a LAN IP is not a secure context')
  assert.equal(shouldRegister({ ...ok, electron: true }), false)
  assert.equal(shouldRegister({ ...ok, protocol: 'file:' }), false)
})

// ---- service worker --------------------------------------------------------------------------------------
function resp(status, body, headers = {}, type = 'basic') {
  const r = new Response(body, { status, headers })
  Object.defineProperty(r, 'type', { value: type })
  return r
}
const keyOf = (r) => (typeof r === 'string' ? r : r.url)

function loadSw({ cacheNames = [], fetchImpl } = {}) {
  const handlers = {}
  const stores = new Map(cacheNames.map((n) => [n, new Map()]))
  const mkCache = (name) => {
    if (!stores.has(name)) stores.set(name, new Map())
    const m = stores.get(name)
    return {
      put: async (r, res) => void m.set(keyOf(r), res),
      match: async (r) => m.get(keyOf(r)),
      addAll: async (urls) => urls.forEach((u) => m.set(new URL(u, 'https://hub.ts.net/app/').href, resp(200, 'x'))),
    }
  }
  const caches = {
    open: async (n) => mkCache(n),
    keys: async () => [...stores.keys()],
    delete: async (n) => stores.delete(n),
    match: async (r) => {
      for (const m of stores.values()) if (m.has(keyOf(r))) return m.get(keyOf(r))
    },
  }
  const self = {
    addEventListener: (t, fn) => (handlers[t] = fn),
    registration: { scope: 'https://hub.ts.net/app/' },
    location: new URL('https://hub.ts.net/app/sw.js'),
    clients: { claim: async () => {} },
  }
  const ctx = { self, caches, fetch: fetchImpl || (async () => resp(200, 'net')), URL, Response, Headers, Promise, console }
  vm.runInNewContext(read('public/sw.js'), ctx)
  return { handlers, stores, ctx }
}
const req = (url, o = {}) => ({ url, method: 'GET', mode: 'cors', destination: '', ...o, headers: new Headers(o.headers || {}) })
// Run a fetch event; resolves with the Response the worker answered with, or 'passthrough' if it did not respondWith.
async function dispatch(sw, request) {
  let answered
  const ev = { request, respondWith: (p) => (answered = Promise.resolve(p)), waitUntil: () => {} }
  sw.handlers.fetch(ev)
  return answered ? await answered : 'passthrough'
}
const cachedUrls = (sw) => [...sw.stores.entries()].flatMap(([n, m]) => [...m.keys()].map((k) => `${n} ${k}`))
const tick = () => new Promise((r) => setTimeout(r, 0))

test('sw: never touches API, WS, status, oauth, or any URL with a query string (token handoff)', async () => {
  const sw = loadSw()
  for (const u of [
    'https://hub.ts.net/api/tasks',
    'https://hub.ts.net/app/api/system',
    'https://hub.ts.net/status',
    'https://hub.ts.net/oauth/device',
    'https://hub.ts.net/ws',
    'https://hub.ts.net/app/?token=abc123&hub=wss://x/ws',
    'https://hub.ts.net/app/assets/index-abc.js?token=abc',
    'https://other.example/app/assets/index-abc.js',
    'https://hub.ts.net/elsewhere/assets/index-abc.js',
  ]) {
    assert.equal(await dispatch(sw, req(u)), 'passthrough', u)
  }
  assert.deepEqual(cachedUrls(sw), [])
})

test('sw: requests with an Authorization header or non-GET are never intercepted or cached', async () => {
  const sw = loadSw()
  const asset = 'https://hub.ts.net/app/assets/index-abc.js'
  assert.equal(await dispatch(sw, req(asset, { headers: { Authorization: 'Bearer secret' } })), 'passthrough')
  assert.equal(await dispatch(sw, req(asset, { method: 'POST' })), 'passthrough')
  assert.deepEqual(cachedUrls(sw), [])
})

test('sw: caches hashed shell assets, serves them cache-first, versioned cache name', async () => {
  let hits = 0
  const sw = loadSw({ fetchImpl: async () => (hits++, resp(200, 'js', { 'content-type': 'text/javascript' })) })
  const u = 'https://hub.ts.net/app/assets/index-abc123.js'
  const a = await dispatch(sw, req(u, { destination: 'script' }))
  assert.equal(await a.text(), 'js')
  await tick()
  const names = [...sw.stores.keys()]
  assert.equal(names.length, 1)
  assert.match(names[0], /^iris-shell-/)
  assert.ok(cachedUrls(sw).some((x) => x.endsWith(u)))
  const b = await dispatch(sw, req(u, { destination: 'script' }))
  assert.equal(await b.text(), 'js')
  assert.equal(hits, 1, 'second request served from cache')
})

test('sw: does not cache errors, opaque, no-store/private, set-cookie, or JSON/event-stream responses', async () => {
  const u = 'https://hub.ts.net/app/assets/index-abc123.js'
  const cases = [
    resp(500, 'err'),
    resp(200, 'x', {}, 'opaque'),
    resp(200, 'x', { 'cache-control': 'no-store' }),
    resp(200, 'x', { 'cache-control': 'private, max-age=60' }),
    resp(200, 'x', { 'set-cookie': 'a=b' }),
    resp(200, '{}', { 'content-type': 'application/json' }),
    resp(200, 'x', { 'content-type': 'text/event-stream' }),
  ]
  for (const r of cases) {
    const sw = loadSw({ fetchImpl: async () => r })
    await dispatch(sw, req(u))
    await tick()
    assert.deepEqual(cachedUrls(sw), [], `cached a response it must not: ${r.status} ${r.type}`)
  }
})

test('sw: navigations are never cached; when the hub is unreachable the offline page is served', async () => {
  const sw = loadSw({
    fetchImpl: async () => {
      throw new TypeError('Failed to fetch')
    },
  })
  let installing
  sw.handlers.install({ waitUntil: (p) => (installing = p) })
  await installing
  const res = await dispatch(sw, req('https://hub.ts.net/app/', { mode: 'navigate' }))
  assert.notEqual(res, 'passthrough')
  assert.ok(res.ok)
  // online navigation: passed through to the network, not stored
  const sw2 = loadSw({ fetchImpl: async () => resp(200, '<html>shell</html>', { 'content-type': 'text/html' }) })
  const r2 = await dispatch(sw2, req('https://hub.ts.net/app/', { mode: 'navigate' }))
  assert.equal(await r2.text(), '<html>shell</html>')
  assert.deepEqual(cachedUrls(sw2), [])
})

test('sw: activate deletes old iris-shell caches and leaves foreign caches alone', async () => {
  const sw = loadSw({ cacheNames: ['iris-shell-old1', 'iris-shell-old2', 'someone-elses'] })
  const life = async (name) => {
    let p
    sw.handlers[name]({ waitUntil: (x) => (p = x) })
    await p
  }
  await life('install') // creates the current cache
  await life('activate')
  const names = [...sw.stores.keys()]
  assert.ok(!names.includes('iris-shell-old1') && !names.includes('iris-shell-old2'))
  assert.ok(names.includes('someone-elses'))
  assert.equal(names.filter((n) => n.startsWith('iris-shell-')).length, 1)
})

test('sw: install does not call skipWaiting (an open session keeps the assets it loaded)', () => {
  assert.doesNotMatch(read('public/sw.js'), /skipWaiting\(/)
})

test('offline page names the hub, offers a retry link, and has no scripts', () => {
  const html = read('public/offline.html')
  assert.match(html, /hub/i)
  assert.match(html, /unreachable|can.t reach|cannot reach/i)
  assert.match(html, /<a [^>]*href="\.\/"/)
  assert.doesNotMatch(html, /<script/i)
  assert.match(html, /Content-Security-Policy/)
})

test('phone layout: ambient honours safe areas and dvh; touch targets reach 44px on coarse pointers', () => {
  const amb = read('src/components/Ambient.jsx')
  assert.match(amb, /env\(safe-area-inset-bottom\)/)
  assert.doesNotMatch(amb, /\d+vh\]/, 'use dvh so the iOS toolbar does not clip it')
  const input = read('src/components/InputBar.jsx')
  assert.match(input, /pointer:coarse\)\]:min-h-11/)
  assert.match(input, /pointer:coarse\)\]:h-11/)
})

test('phone layout: Devices and System collapse their 3-column rows below md', () => {
  assert.match(read('src/views/DevicesView.jsx'), /max-md:grid-cols-\[minmax\(0,1fr\)_auto\]/)
  assert.match(read('src/views/SystemView.jsx'), /max-md:grid-cols-\[minmax\(0,1fr\)_auto\]/)
})
