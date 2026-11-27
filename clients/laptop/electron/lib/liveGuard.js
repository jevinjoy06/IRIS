// Live view guard (main process). Pure functions plus a small factory with everything Electron injected.
//  * Allow-list of origins = the shipped catalog (electron/lib/live_catalog.json, a synced copy of
//    hub/livecams/catalog.json) plus hosts the owner confirmed in a NATIVE dialog (userData/live_hosts.json).
//  * subFrame / media requests the app makes to any other origin are blocked (defence in depth next to the page CSP).
//  * fetchProxy: a narrow GET for hls entries whose CDN blocks cross-origin reads. https only, allow-listed origin,
//    size and time capped, no cookies or credentials, bytes returned to the player and kept nowhere (no disk, no hub).
//  * A host (shipped or owner-confirmed) is also refused when it RESOLVES to private space (loopback, RFC1918,
//    link-local, CGNAT, IPv4-mapped / NAT64 / 6to4 forms of those): the name is resolved once, every answer is
//    checked, and the request connects to that exact checked address (pinned lookup), so DNS rebinding cannot swap it.
//  * `active` mirrors "a live tile is on screen" so Ctrl+Shift+L (lookhere) refuses and never captures it. It is
//    owned per sender: only the sender that raised it can clear it, and it lasts until that sender closes the tile
//    or goes away (no timeout a hung or hostile page could wait out).
// Nothing here records, samples or analyses a stream.
const dns = require('node:dns')
const https = require('node:https')

const YT_EMBED = 'https://www.youtube-nocookie.com'
const MAX_BYTES = 12 * 1024 * 1024
const TIMEOUT_MS = 15000
const HOST_RE = /^[a-z0-9]([a-z0-9.-]{1,200})$/

// Names that resolve to private space by design; mirrors hub/livecams BLOCKED_SUFFIXES. Resolution is still checked.
const BLOCKED_SUFFIXES = ['.local', '.internal', '.localhost', '.lan', '.home', '.home.arpa', '.corp', '.intranet', '.private', '.test',
  '.invalid', '.example', '.nip.io', '.sslip.io', '.xip.io', '.localtest.me', '.lvh.me', '.traefik.me', '.nip.direct', '.local.gd',
  '.vcap.me', '.lacolhost.com']

function blockedHostname(host) {
  const h = String(host || '').toLowerCase().replace(/\.$/, '')
  return h === 'localhost' || BLOCKED_SUFFIXES.some((s) => h === s.slice(1) || h.endsWith(s))
}

function parseV4(text) {
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(text)
  if (!m) return null
  const o = m.slice(1).map(Number)
  return o.every((n) => n <= 255) ? o : null
}

function blockedV4([a, b, c]) {
  return a === 0 || a === 10 || a === 127 || a >= 224 ||
    (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) || (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) || (a === 192 && b === 0 && c <= 2) || (a === 198 && (b === 18 || b === 19)) ||
    (a === 198 && b === 51 && c === 100) || (a === 203 && b === 0 && c === 113)
}

// Expand an IPv6 literal to eight 16-bit groups (null if malformed). Accepts a trailing dotted quad.
function parseV6(text) {
  let t = String(text).toLowerCase()
  const zone = t.indexOf('%')
  if (zone >= 0) t = t.slice(0, zone)
  const dq = /(\d+\.\d+\.\d+\.\d+)$/.exec(t)
  if (dq) {
    const o = parseV4(dq[1])
    if (!o) return null
    t = t.slice(0, dq.index) + ((o[0] << 8) | o[1]).toString(16) + ':' + ((o[2] << 8) | o[3]).toString(16)
  }
  const halves = t.split('::')
  if (halves.length > 2) return null
  const side = (x) => (x === '' ? [] : x.split(':'))
  const head = side(halves[0])
  const tail = halves.length === 2 ? side(halves[1]) : []
  if (halves.length === 1 && head.length !== 8) return null
  const fill = 8 - head.length - tail.length
  if (halves.length === 2 && fill < 1) return null
  const groups = [...head, ...Array(halves.length === 2 ? fill : 0).fill('0'), ...tail]
  if (groups.length !== 8 || !groups.every((g) => /^[0-9a-f]{1,4}$/.test(g))) return null
  return groups.map((g) => parseInt(g, 16))
}

// True when `addr` is anything but a plain public unicast address. Unparseable input is blocked (fail closed).
function isBlockedAddress(addr) {
  const text = String(addr || '').trim().replace(/^\[|\]$/g, '')
  const v4 = parseV4(text)
  if (v4) return blockedV4(v4)
  const g = parseV6(text)
  if (!g) return true
  const embedded = (hi, lo) => blockedV4([hi >> 8, hi & 255, lo >> 8, lo & 255])
  if (g.slice(0, 7).every((x) => x === 0) && (g[7] === 0 || g[7] === 1)) return true // :: and ::1
  if (g.slice(0, 5).every((x) => x === 0) && (g[5] === 0xffff || g[5] === 0)) return embedded(g[6], g[7]) // mapped / compatible
  if (g[0] === 0x64 && g[1] === 0xff9b && g.slice(2, 6).every((x) => x === 0)) return embedded(g[6], g[7]) // NAT64
  if (g[0] === 0x64 && g[1] === 0xff9b && g[2] === 1) return true // local-use NAT64 prefix
  if (g[0] === 0x2002) return embedded(g[1], g[2]) // 6to4
  if (g[0] === 0x2001 && g[1] === 0) return true // Teredo
  if ((g[0] & 0xfe00) === 0xfc00 || (g[0] & 0xffc0) === 0xfe80 || (g[0] & 0xff00) === 0xff00) return true // ULA, link-local, multicast
  if (g[0] === 0x100 && g[1] === 0 && g[2] === 0 && g[3] === 0) return true // discard-only
  if (g[0] === 0x2001 && g[1] === 0xdb8) return true // documentation
  return false
}

const cleanRequester = (who) => {
  const t = String(who ?? '').replace(/[\u0000-\u001f\u007f]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 60)
  return t || 'an unnamed page request'
}

// Resolve once; refuse if ANY answer is non-public; return the first address to pin the connection to.
async function resolvePublic(host, resolve) {
  let answers
  try { answers = await resolve(host) } catch { return { error: 'host did not resolve' } }
  if (!Array.isArray(answers) || !answers.length) return { error: 'host did not resolve' }
  if (answers.some((a) => !a || isBlockedAddress(a.address))) return { error: 'host resolves to a private address' }
  const a = answers[0]
  return { pin: { address: a.address, family: a.family || (a.address.includes(':') ? 6 : 4) } }
}

const defaultResolve = (host) => dns.promises.lookup(host, { all: true, verbatim: true })

// GET over https that connects to the pre-checked address (not a fresh lookup) while still validating the
// certificate for the real hostname. Returns the small subset of the fetch Response API that fetchProxy uses.
function pinnedFetch(url, { method = 'GET', headers = {}, signal, pin }) {
  return new Promise((resolve, reject) => {
    const u = new URL(url)
    const req = https.request({
      hostname: u.hostname, servername: u.hostname, path: u.pathname + u.search, method, headers, signal,
      lookup: (_h, o, cb) => (o && o.all ? cb(null, [{ address: pin.address, family: pin.family }]) : cb(null, pin.address, pin.family)),
    }, (res) => {
      resolve({
        status: res.statusCode, ok: res.statusCode >= 200 && res.statusCode < 300,
        headers: { get: (k) => { const v = res.headers[String(k).toLowerCase()]; return (Array.isArray(v) ? v[0] : v) ?? null } },
        arrayBuffer: () => new Promise((ok, bad) => {
          const parts = []
          let n = 0
          res.on('data', (c) => { n += c.length; if (n > MAX_BYTES) { res.destroy(); bad(new Error('too large')) } else parts.push(c) })
          res.on('end', () => ok(Buffer.concat(parts).buffer.slice(0, n)))
          res.on('error', bad)
        }),
      })
    })
    req.on('error', reject)
    req.end()
  })
}

function originOf(url) {
  try {
    const u = new URL(url)
    if (u.protocol !== 'https:' || u.username || u.password || u.port) return null
    return u.origin
  } catch {
    return null
  }
}

function entryOrigin(e) {
  if (e && e.kind === 'youtube-live') return YT_EMBED
  return e && typeof e.url === 'string' ? originOf(e.url) : null
}

function shippedOrigins(catalog) {
  const out = { all: new Set(), hls: new Set() }
  for (const e of Array.isArray(catalog?.entries) ? catalog.entries : []) {
    if (!e || !['hls', 'youtube-live', 'embed'].includes(e.kind)) continue
    const o = entryOrigin(e)
    if (!o) continue
    out.all.add(o)
    if (e.kind === 'hls') out.hls.add(o)
  }
  return out
}

// Should the app's own subframe / media request be allowed? Only requests made by IRIS's top frame are policed.
function allowRequest({ resourceType, url, frameIsTop = true }, allowed) {
  if (!['subFrame', 'media'].includes(resourceType) || !frameIsTop) return true
  if (!/^https?:/i.test(url)) return true // blob:, data:, file:, devtools://: not network origins
  const o = originOf(url)
  return o !== null && allowed.has(o)
}

function createLiveGuard({ catalog, loadOwnerHosts = () => [], saveOwnerHosts = () => {}, confirmDialog = async () => false, fetchImpl = pinnedFetch, resolve = defaultResolve, onActiveChange = () => {}, log = () => {} }) {
  const shipped = shippedOrigins(catalog)
  let owner = new Set((() => { try { return loadOwnerHosts() } catch { return [] } })().filter((h) => typeof h === 'string' && HOST_RE.test(h) && !blockedHostname(h)).map((h) => `https://${h}`))
  const activeBy = new Set() // senders (webContents ids) that currently show a live tile

  let last = false
  const notify = () => { // lets main.js mirror the flag to a file the device-side screenshot helper checks
    const now = activeBy.size > 0
    if (now !== last) { last = now; try { onActiveChange(now) } catch (e) { log(`live flag not mirrored (${e?.message || 'error'})`) } }
  }

  const allowed = () => new Set([...shipped.all, ...owner])
  const hlsAllowed = () => new Set([...shipped.hls, ...owner])

  async function fetchProxy(url, hops = 0) {
    if (hops > 3) return { ok: false, status: 0, error: 'too many redirects' }
    const origin = originOf(url)
    if (!origin || !hlsAllowed().has(origin)) return { ok: false, status: 0, error: 'origin not allowed' }
    const checked = await resolvePublic(new URL(url).hostname, resolve)
    if (checked.error) return { ok: false, status: 0, error: checked.error }
    const ctl = new AbortController()
    const timer = setTimeout(() => ctl.abort(), TIMEOUT_MS)
    try {
      const res = await fetchImpl(url, { method: 'GET', credentials: 'omit', redirect: 'manual', signal: ctl.signal, headers: { Accept: '*/*' }, pin: checked.pin })
      if (res.status >= 300 && res.status < 400) {
        const loc = res.headers.get('location')
        const next = loc ? originOf(new URL(loc, url).href) : null
        if (next !== origin) return { ok: false, status: res.status, error: 'redirect off origin refused' }
        return fetchProxy(new URL(loc, url).href, hops + 1)
      }
      const len = Number(res.headers.get('content-length') || 0)
      if (len > MAX_BYTES) return { ok: false, status: res.status, error: 'too large' }
      const buf = Buffer.from(await res.arrayBuffer())
      if (buf.byteLength > MAX_BYTES) return { ok: false, status: res.status, error: 'too large' }
      return { ok: res.ok, status: res.status, contentType: res.headers.get('content-type') || '', body: buf }
    } catch (e) {
      log(`live fetch failed (${e?.name || 'error'})`)
      return { ok: false, status: 0, error: 'fetch failed' }
    } finally {
      clearTimeout(timer)
    }
  }

  // The owner adds a stream on a new host: a native confirmation shows the host AND who asked; only "yes" extends
  // the allow-list. Names that resolve to private space by design are refused before any dialog is shown.
  async function confirmHost(host, requester) {
    const h = String(host || '').trim().toLowerCase()
    if (!HOST_RE.test(h) || !h.includes('.') || /^[0-9.]+$/.test(h) || blockedHostname(h)) return { ok: false, error: 'bad host' }
    if (allowed().has(`https://${h}`)) return { ok: true, already: true }
    const yes = await confirmDialog(h, cleanRequester(requester))
    if (!yes) return { ok: false, error: 'not confirmed' }
    owner = new Set([...owner, `https://${h}`])
    try { saveOwnerHosts([...owner].map((o) => new URL(o).hostname)) } catch (e) { log(`live hosts not saved (${e?.message || 'error'})`) }
    return { ok: true }
  }

  return {
    allowed, hlsAllowed, fetchProxy, confirmHost,
    onBeforeRequest: (details, cb) => {
      const frameIsTop = details.frame ? details.frame.parent == null : true
      cb({ cancel: !allowRequest({ resourceType: details.resourceType, url: details.url, frameIsTop }, allowed()) })
    },
    // YouTube embeds refuse a null (file://) referrer; give its embed origin a fixed, harmless one. Nothing else changes.
    onBeforeSendHeaders: (details, cb) => {
      const h = { ...details.requestHeaders }
      if (originOf(details.url) === YT_EMBED && details.resourceType === 'subFrame') h.Referer = 'https://iris.invalid/'
      cb({ requestHeaders: h })
    },
    // Per-sender: a sender can only raise or clear its own claim. No timeout; it ends on close or when the sender goes.
    setActive: (v, sender = 'default') => { if (v === true) activeBy.add(sender); else activeBy.delete(sender); notify() },
    ownerGone: (sender) => { activeBy.delete(sender); notify() },
    isActive: () => activeBy.size > 0,
  }
}

module.exports = { createLiveGuard, isBlockedAddress, blockedHostname, allowRequest, originOf, entryOrigin, shippedOrigins, YT_EMBED, MAX_BYTES }
