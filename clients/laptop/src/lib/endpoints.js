// Endpoint ladder (R3-09b): JS port of clients/laptop/endpoints.py. Both read
// tests/fixtures/endpoints.json and must make identical choices.
//
// Security: every rung must pass a static policy (SE-03: no public hosts) and a live check
// (auth + hub_id pin) before it can be chosen. Policy-refused rungs are never probed, so the
// token is never sent there.
export const LEGACY_DEFAULT = 'ws://localhost:7865/ws'

// host -> { v: 4|6, n: BigInt } or null
function parseIp(host) {
  const h = host.replace(/^\[|\]$/g, '')
  const m4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(h)
  if (m4) {
    const o = m4.slice(1).map(Number)
    if (o.some((x) => x > 255)) return null
    return { v: 4, n: o.reduce((a, x) => (a << 8n) | BigInt(x), 0n) }
  }
  if (!h.includes(':') || !/^[0-9a-f:]+$/i.test(h)) return null
  const halves = h.split('::')
  if (halves.length > 2) return null
  const grp = (s) => (s ? s.split(':') : [])
  const head = grp(halves[0])
  const tail = halves.length === 2 ? grp(halves[1]) : []
  const fill = 8 - head.length - tail.length
  if (halves.length === 1 ? head.length !== 8 : fill < 1) return null
  const all = [...head, ...Array(halves.length === 2 ? fill : 0).fill('0'), ...tail]
  if (all.some((g) => !/^[0-9a-f]{1,4}$/i.test(g))) return null
  return { v: 6, n: all.reduce((a, g) => (a << 16n) | BigInt(parseInt(g, 16)), 0n) }
}

function inNet(ip, cidr) {
  const [base, bitsStr] = String(cidr).split('/')
  const b = parseIp(base)
  if (!b || b.v !== ip.v) return false
  const total = ip.v === 4 ? 32 : 128
  const bits = bitsStr === undefined ? total : Number(bitsStr)
  if (!Number.isInteger(bits) || bits < 0 || bits > total) return false
  const shift = BigInt(total - bits)
  return ip.n >> shift === b.n >> shift
}

const TS_NETS = ['100.64.0.0/10', 'fd7a:115c:a1e0::/48']
const LOOPBACK = ['127.0.0.0/8', '::1/128']
// Explicit plaintext-LAN list, mirrored by _PRIVATE in endpoints.py; tests/fixtures/private_ranges.json pins both.
const PRIVATE = ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', 'fc00::/7', 'fe80::/10']

const pick = (cfg, snake, camel, dflt) => cfg[snake] ?? cfg[camel] ?? dflt

export function urlsFromConfig(cfg = {}) {
  const urls = pick(cfg, 'hub_urls', 'hubUrls')
  if (Array.isArray(urls) && urls.length) return urls.map(String)
  return [String(cfg.hub_url || cfg.hubUrl || LEGACY_DEFAULT)]
}

// null if the rung may be used, else a refusal reason code.
export function checkPolicy(url, { allowLan = false, lanSubnets = [], isHub = false, legacy = false } = {}) {
  let u
  try {
    u = new URL(url)
  } catch {
    return 'bad_scheme'
  }
  const host = u.hostname.toLowerCase().replace(/\.$/, '')
  if (!['ws:', 'wss:'].includes(u.protocol) || !host) return 'bad_scheme'
  if (host === 'localhost') return isHub || legacy ? null : 'not_hub'
  const ip = parseIp(host)
  if (!ip) {
    if (host.endsWith('.ts.net')) return null
    // legacy single hub_url only: a dotless name or *.local/.lan resolves on the local network, not the internet
    return legacy && (!host.includes('.') || /\.(local|lan)$|\.home\.arpa$/.test(host)) ? null : 'public_host'
  }
  if (LOOPBACK.some((n) => inNet(ip, n))) return isHub || legacy ? null : 'not_hub'
  if (TS_NETS.some((n) => inNet(ip, n))) return null
  if (PRIVATE.some((n) => inNet(ip, n))) {
    if (legacy) return null // a single owner-typed hub_url on a private network keeps working
    if (!allowLan) return 'lan_disabled'
    return lanSubnets.some((n) => inNet(ip, n)) ? null : 'lan_subnet'
  }
  return 'public_host'
}

// probe(url) -> Promise<{ok, auth, hub_id, latency_ms} | null>; only called for rungs that pass policy.
// Probes run in parallel; the choice is deterministic (sticky if still passing, else first in list order).
export async function choose(cfg, probe, sticky = null) {
  const urls = urlsFromConfig(cfg)
  const list = pick(cfg, 'hub_urls', 'hubUrls')
  const legacy = !(Array.isArray(list) && list.length)
  const pin = pick(cfg, 'hub_id', 'hubId', null)
  const policy = {
    allowLan: Boolean(pick(cfg, 'allow_lan', 'allowLan')),
    lanSubnets: pick(cfg, 'lan_subnets', 'lanSubnets', []) || [],
    isHub: Boolean(pick(cfg, 'is_hub', 'isHub')),
    legacy,
  }
  const results = await Promise.all(
    urls.map(async (url) => {
      const why = checkPolicy(url, policy) || (!legacy && !pin ? 'no_hub_id' : null) // a ladder needs an identity pin
      if (why) return { url, why }
      try {
        return { url, r: await probe(url) }
      } catch {
        return { url, r: null } // unreachable: the rung simply does not pass
      }
    }),
  )
  const refused = {}
  const passing = []
  for (const { url, why, r } of results) {
    if (why) {
      refused[url] = why
      continue
    }
    if (!r || !r.ok || !r.auth) continue
    if (pin && r.hub_id !== pin) {
      refused[url] = 'hub_id_mismatch'
      continue
    }
    passing.push(url)
  }
  if (sticky && passing.includes(sticky)) return { url: sticky, refused }
  return { url: passing[0] ?? null, refused }
}

const hex = (buf) => [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('')
const hmac = async (keyBytes, msg) => {
  const k = await globalThis.crypto.subtle.importKey('raw', keyBytes, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign'])
  return globalThis.crypto.subtle.sign('HMAC', k, new TextEncoder().encode(msg))
}

// Challenge response keyed by a one-way derivation of the shared token (the token is never sent).
// Mirrors identity_proof in endpoints.py and hub/hub_id.py.
// With `host` (the host[:port] the client dialed, default ports dropped) and `chan` the proof is bound to them (R4-F L4).
export async function identityProof(token, nonce, hubId, host = '', chan = '') {
  const key = await hmac(new TextEncoder().encode(String(token)), 'iris-hub-identity-v1')
  return hex(await hmac(key, host || chan ? `${nonce}|${hubId}|${host}|${chan}` : `${nonce}|${hubId}`))
}

export const PROOF_CHAN = 'probe'
// URL.host already omits a scheme's default port; ws:/wss: are swapped to http:/https: first so :80/:443 drop.
export const proofHost = (base) => new URL(base).host.toLowerCase()

const timingSafeEq = (a, b) => {
  if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) return false
  let d = 0
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i)
  return d === 0
}

// Real probe. Identity first: an unauthenticated challenge (/api/hub-identity) must return a proof only a
// holder of the token can compute; the bearer token is sent only after that verifies. Redirects are never
// followed (a 3xx is a failed rung), so the token reaches only the policy-approved host.
// A paired/OAuth device passes `proof: { key, keyId }` (its own revocable key and grant id, issued by the hub at
// pairing); the challenge is then keyed on it. Without it the shared token is the key (legacy).
export function httpProbeFactory(token, { timeoutMs = 200, fetch: f = globalThis.fetch, proof = null } = {}) {
  const signKey = proof?.key || token
  const kid = proof?.key && proof?.keyId ? `&kid=${encodeURIComponent(proof.keyId)}` : ''
  const sig = (ms) => (typeof AbortSignal !== 'undefined' && AbortSignal.timeout ? AbortSignal.timeout(ms) : undefined)
  return async function probe(url) {
    const base = url.replace(/^wss:/, 'https:').replace(/^ws:/, 'http:').replace(/\/ws\/?$/, '')
    const t0 = Date.now()
    try {
      const nonce = hex(globalThis.crypto.getRandomValues(new Uint8Array(16)))
      const s = await f(`${base}/api/hub-identity?chan=${PROOF_CHAN}&nonce=${nonce}${kid}`, { signal: sig(timeoutMs), redirect: 'error' })
      if (!s.ok) return null
      const id = await s.json()
      const hubId = id && typeof id === 'object' ? id.hub_id : null
      if (typeof hubId !== 'string' || !timingSafeEq(id.proof, await identityProof(signKey, nonce, hubId, proofHost(base), PROOF_CHAN))) return null
      const d = await f(base + '/api/devices', {
        headers: { Authorization: `Bearer ${token}` }, signal: sig(timeoutMs * 5), redirect: 'error',
      })
      if (!d.ok) return null
      return { ok: true, auth: true, hub_id: hubId, latency_ms: Date.now() - t0 }
    } catch {
      return null
    }
  }
}
