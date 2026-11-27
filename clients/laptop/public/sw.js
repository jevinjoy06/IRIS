/* IRIS shell service worker.
 *
 * Purpose: let the installed web app open its (static) UI and say "hub unreachable" instead of a browser error page.
 * It is deliberately dumb and deliberately narrow. Security rules, each covered by test/pwa.test.mjs:
 *   - Caches ONLY an allowlist of static shell files (hashed /assets/*, icons, manifest, offline page) under this scope.
 *   - Never intercepts API, WebSocket, status, OAuth or any other path, any cross-origin request, any non-GET,
 *     any request carrying an Authorization header, or any URL with a query string (the ?token= handoff).
 *   - Never stores a response that is not a plain 200, or that says no-store/private, sets a cookie, or is JSON/SSE.
 *   - Navigations are never cached; when the network is down they get offline.html.
 *   - The cache name carries the build id; activate deletes every older iris-shell-* cache.
 *   - No skipWaiting: an open session keeps the assets it loaded until it is closed.
 */
const BUILD = '__IRIS_BUILD__' // stamped by vite.config.js at build time
const PREFIX = 'iris-shell-'
const CACHE = PREFIX + BUILD
const SCOPE = new URL(self.registration.scope)
const OFFLINE = new URL('offline.html', SCOPE).href
const PRECACHE = ['offline.html', 'manifest.webmanifest', 'icons/icon-192.png', 'icons/icon-512.png', 'icons/apple-touch-icon.png'].map((p) => new URL(p, SCOPE).href)

// Paths (relative to scope) the worker may serve and store. Everything else is left to the browser.
const IMMUTABLE = /^assets\/[A-Za-z0-9._-]+\.(?:js|css|woff2?|png|svg|webp|ico)$/ // content-hashed: cache-first
const MUTABLE = /^(?:icons\/[A-Za-z0-9._-]+\.png|manifest\.webmanifest|offline\.html)$/ // network-first, cache fallback

function classify(request) {
  if (request.method !== 'GET') return null
  if (request.headers.get('authorization')) return null
  let url
  try {
    url = new URL(request.url)
  } catch (e) {
    return null
  }
  if (url.origin !== SCOPE.origin || url.search || url.hash) return null
  if (!url.pathname.startsWith(SCOPE.pathname)) return null
  const rel = url.pathname.slice(SCOPE.pathname.length)
  if (IMMUTABLE.test(rel)) return 'immutable'
  if (MUTABLE.test(rel)) return 'mutable'
  return null
}

function storable(res) {
  if (!res || res.status !== 200 || res.type !== 'basic') return false
  const cc = (res.headers.get('cache-control') || '').toLowerCase()
  if (/no-store|private/.test(cc)) return false
  if (res.headers.get('set-cookie')) return false
  const ct = (res.headers.get('content-type') || '').toLowerCase()
  if (ct.includes('json') || ct.includes('event-stream')) return false
  return true
}

async function remember(request, res) {
  if (!storable(res)) return
  const cache = await caches.open(CACHE)
  await cache.put(request, res.clone())
}

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)))
})

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const names = await caches.keys()
      await Promise.all(names.filter((n) => n.startsWith(PREFIX) && n !== CACHE).map((n) => caches.delete(n)))
      await self.clients.claim()
    })(),
  )
})

self.addEventListener('fetch', (event) => {
  const request = event.request
  if (request.mode === 'navigate') {
    // Network only. If the hub (or the tailnet) is unreachable, say so.
    event.respondWith(
      fetch(request).catch(async () => (await caches.match(OFFLINE)) || new Response('IRIS hub unreachable', { status: 503, headers: { 'content-type': 'text/plain' } })),
    )
    return
  }
  const kind = classify(request)
  if (!kind) return
  if (kind === 'immutable') {
    event.respondWith(
      (async () => {
        const hit = await caches.match(request)
        if (hit) return hit
        const res = await fetch(request)
        remember(request, res).catch(() => {})
        return res
      })(),
    )
    return
  }
  event.respondWith(
    fetch(request)
      .then((res) => {
        remember(request, res).catch(() => {})
        return res
      })
      .catch(async () => (await caches.match(request)) || Response.error()),
  )
})
