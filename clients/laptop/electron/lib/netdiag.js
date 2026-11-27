// R4-04a: why can't this device reach the hub? Runs the ladder of design-review-r4 section 1.3 in order, first match wins.
// Pure `diagnose(facts)` (shared test fixture tests/fixtures/netdiag_cases.json with clients/laptop/netdiag.py) plus
// `gatherFacts` which collects the facts with read-only checks: `tailscale status --json` (fixed argv, via discover.js),
// one TCP connect, one signed GET of the public identity endpoint. Nothing here sends a token or a code.
// Results are cached for 15 s per hub address.
const net = require('net')
const { tailscaleStatus } = require('./discover')
const { verifyIdentitySignature } = require('../oauth_core')
const crypto = require('crypto')
const http = require('http')

const CACHE_MS = 15000
const TCP_TIMEOUT_MS = 2000

// state number -> id (the owner-facing copy lives in src/lib/health.js and the shared fixture)
const STATE_IDS = {
  1: 'ts-missing', 2: 'ts-off', 3: 'ts-other-account', 4: 'hub-offline', 5: 'hub-not-running',
  6: 'hub-changed', 7: 'device-removed', 8: 'ollama-degraded', 9: 'safe-mode', 10: 'relay',
}

// facts -> { state: 0..10 (0 = nothing wrong), id, facts: { last_seen, peer_name, backend_state, reason } }
function diagnose(facts) {
  const f = facts || {}
  const ts = f.tailscale || {}
  const out = (state) => ({
    state,
    id: STATE_IDS[state] || null,
    facts: { last_seen: ts.last_seen || null, peer_name: ts.peer_name || null, backend_state: ts.backend || null, reason: (f.safe_mode && f.safe_mode.reason) || null },
  })
  if (!f.local_hub) {
    if (ts.cli === false) return out(1)
    if (ts.backend && ts.backend !== 'Running') return out(2)
    if (ts.hub_peer === 'missing') return out(3)
    if (ts.peer_online === false) return out(4)
  }
  if (f.tcp === 'refused' || f.tcp === 'timeout') return out(5)
  if (f.identity === 'mismatch') return out(6)
  if (f.close_code === 4401 && f.refresh_error === 'invalid_grant' && f.oauth_device) return out(7)
  if (f.connected && f.ollama === 'degraded') return out(8)
  if (f.connected && f.safe_mode && f.safe_mode.active) return out(9)
  if (f.connected && f.route === 'relay') return out(10)
  return out(0)
}

const isLoopbackHost = (h) => h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]'

function parseHub(url) {
  try {
    const u = new URL(String(url).replace(/^ws/, 'http'))
    return { host: u.hostname.replace(/^\[|\]$/g, ''), port: Number(u.port) || 7865 }
  } catch {
    return null
  }
}

// -> 'open' | 'refused' | 'timeout'
function tcpProbe(host, port, { timeoutMs = TCP_TIMEOUT_MS, connect = net.connect } = {}) {
  return new Promise((resolve) => {
    let done = false
    const finish = (v, s) => {
      if (done) return
      done = true
      try { s && s.destroy() } catch { /* already closed */ }
      resolve(v)
    }
    const s = connect({ host, port })
    s.setTimeout(timeoutMs, () => finish('timeout', s))
    s.once('connect', () => finish('open', s))
    s.once('error', (err) => finish(err && err.code === 'ECONNREFUSED' ? 'refused' : 'timeout', s))
  })
}

function getJson(host, port, path, timeoutMs = TCP_TIMEOUT_MS) {
  return new Promise((resolve) => {
    const req = http.get({ host, port, path, timeout: timeoutMs }, (res) => {
      let body = ''
      res.on('data', (c) => { if (body.length < 65536) body += c })
      res.on('end', () => { try { resolve(res.statusCode === 200 ? JSON.parse(body) : null) } catch { resolve(null) } })
    })
    req.on('timeout', () => req.destroy())
    req.on('error', () => resolve(null))
  })
}

// the hub's peer entry: matched by its Tailscale address or host name
function findPeer(status, host) {
  const peers = Object.values((status && status.Peer) || {})
  const h = String(host).toLowerCase()
  return peers.find((p) => (p.TailscaleIPs || []).includes(h) || String(p.HostName || '').toLowerCase() === h || String(p.DNSName || '').toLowerCase().replace(/\.$/, '') === h) || null
}

function relativeAgo(iso, now = Date.now()) {
  const t = Date.parse(iso || '')
  if (!Number.isFinite(t)) return null
  const mins = Math.max(0, Math.round((now - t) / 60000))
  if (mins < 2) return 'a moment ago'
  if (mins < 120) return `${mins} min ago`
  const hrs = Math.round(mins / 60)
  return hrs < 48 ? `${hrs} h ago` : `${Math.round(hrs / 24)} days ago`
}

// ctx: { hubUrl, pinnedKey, closeCode, refreshError, oauthDevice, connected, hubStatus: {ollama:{status}, safe_mode:{active,reason}} }
async function gatherFacts(ctx, deps = {}) {
  const hub = parseHub(ctx.hubUrl)
  const local = !hub || isLoopbackHost(hub.host)
  const facts = {
    local_hub: local, tailscale: { cli: true, backend: null, hub_peer: 'unknown', peer_online: null, last_seen: null, peer_name: null },
    tcp: 'unknown', identity: 'unknown', close_code: ctx.closeCode ?? null, refresh_error: ctx.refreshError ?? null,
    oauth_device: ctx.oauthDevice !== false, ollama: (ctx.hubStatus && ctx.hubStatus.ollama && ctx.hubStatus.ollama.status) || null,
    safe_mode: (ctx.hubStatus && ctx.hubStatus.safe_mode) || null, route: 'unknown', connected: Boolean(ctx.connected),
  }
  if (!hub) return facts
  if (!local) {
    const st = await (deps.tailscaleStatus || tailscaleStatus)({ exec: deps.exec })
    if (st.missing) facts.tailscale.cli = false
    else if (!st.error) {
      facts.tailscale.backend = st.BackendState || null
      if (st.BackendState === 'Running') {
        const peer = findPeer(st, hub.host)
        // an address that is not on the tailnet at all (LAN, DNS name) cannot be judged by the peer list
        const onTailnet = /^100\./.test(hub.host) || /^fd7a:/i.test(hub.host) || Boolean(peer)
        if (onTailnet) {
          facts.tailscale.hub_peer = peer ? 'found' : 'missing'
          if (peer) {
            facts.tailscale.peer_online = peer.Online === true
            facts.tailscale.last_seen = peer.Online === true ? null : relativeAgo(peer.LastSeen, deps.now)
            facts.tailscale.peer_name = String(peer.HostName || '').slice(0, 63) || null
            facts.route = peer.Relay && !peer.CurAddr ? 'relay' : 'direct'
          }
        }
      }
    }
  }
  const skipProbe = !local && (!facts.tailscale.cli || (facts.tailscale.backend && facts.tailscale.backend !== 'Running') || facts.tailscale.hub_peer === 'missing' || facts.tailscale.peer_online === false)
  if (!skipProbe) {
    facts.tcp = await (deps.tcpProbe || tcpProbe)(hub.host, hub.port)
    if (facts.tcp === 'open' && ctx.pinnedKey) {
      const nonce = crypto.randomBytes(16).toString('hex')
      const body = await (deps.getJson || getJson)(hub.host, hub.port, `/api/hub-identity?nonce=${nonce}`)
      if (body && typeof body.pubkey === 'string' && typeof body.sig === 'string' && verifyIdentitySignature(body.pubkey, body.sig, nonce, `${hub.host}:${hub.port}`.toLowerCase(), '')) {
        facts.identity = body.pubkey === ctx.pinnedKey ? 'match' : 'mismatch'
      }
    }
  }
  return facts
}

const cache = new Map()

async function runDiagnosis(ctx, deps = {}) {
  const now = (deps.clock || Date.now)()
  const key = String(ctx.hubUrl || '')
  const hit = cache.get(key)
  if (hit && now - hit.at < CACHE_MS && !ctx.force) return hit.result
  const result = diagnose(await gatherFacts(ctx, deps))
  cache.set(key, { at: now, result })
  return result
}

function clearCache() {
  cache.clear()
}

module.exports = { diagnose, gatherFacts, runDiagnosis, clearCache, tcpProbe, findPeer, relativeAgo, parseHub, STATE_IDS, CACHE_MS }
