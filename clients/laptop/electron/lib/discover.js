// R4-02a: find the owner's own IRIS hub on the tailnet. Runs in the Electron main process.
//   1. `tailscale status --json` (fixed argv, 3 s timeout)
//   2. keep peers that are Online AND belong to the same Tailscale user as this device (the owner's own devices, never
//      nodes shared in from somebody else), at most 32; the hub on this very PC (loopback) is probed too
//   3. probe GET http://<ip>:7865/api/hub-identity?nonce=<hex> 8 at a time, 800 ms each, and verify the Ed25519
//      signature over (nonce | the host:port we dialed | channel) with the key the hub presents
// Nothing here ever sends a pairing code or a token: discovery only reads the public identity endpoint. The two safety
// words are computed LOCALLY from the verified public key; a "words" field in the reply is never trusted. The display
// name is not signed, so it is sanitized and treated as a label only: the words and the pinned key are the identity.
const { execFile } = require('child_process')
const fs = require('fs')
const http = require('http')
const crypto = require('crypto')
const { verifyIdentitySignature, hubFingerprint } = require('../oauth_core')
const { wordsFor, formatWords } = require('./safety_words')

const MAX_PEERS = 32
const PROBE_CONCURRENCY = 8
const PROBE_TIMEOUT_MS = 800
const STATUS_TIMEOUT_MS = 3000
const DEFAULT_PORT = 7865
const STAGING_PORT = 7866 // the staging hub of the release flow; probed as well so a live and a staging hub on one PC are both listed

function tailscaleBin(platform = process.platform, exists = fs.existsSync, env = process.env) {
  if (platform === 'win32') {
    const cand = `${env.ProgramFiles || 'C:\\Program Files'}\\Tailscale\\tailscale.exe`
    if (exists(cand)) return cand
  }
  return 'tailscale'
}

// -> parsed status JSON, or { missing: true } when the CLI is not installed, or { error } for any other failure
function tailscaleStatus({ exec = execFile, bin = tailscaleBin() } = {}) {
  return new Promise((resolve) => {
    exec(bin, ['status', '--json'], { timeout: STATUS_TIMEOUT_MS, windowsHide: true, maxBuffer: 8 * 1024 * 1024 }, (err, stdout) => {
      if (err) return resolve(err.code === 'ENOENT' ? { missing: true } : { error: String(err.message || err).slice(0, 200) })
      try {
        resolve(JSON.parse(String(stdout)))
      } catch {
        resolve({ error: 'unreadable tailscale output' })
      }
    })
  })
}

const isV4 = (ip) => /^\d{1,3}(\.\d{1,3}){3}$/.test(ip)

// The owner's own online peers: [{ hostname, ip }], at most MAX_PEERS, never this machine itself
function ownPeers(status) {
  const me = status && status.Self
  if (!status || !me || status.BackendState !== 'Running') return []
  const out = []
  for (const peer of Object.values(status.Peer || {})) {
    if (!peer || peer.Online !== true || peer.UserID !== me.UserID) continue
    const ips = Array.isArray(peer.TailscaleIPs) ? peer.TailscaleIPs : []
    const ip = ips.find(isV4)
    if (!ip) continue
    out.push({ hostname: String(peer.HostName || '').slice(0, 63), ip })
    if (out.length >= MAX_PEERS) break
  }
  return out
}

// Strip control characters, collapse whitespace, cap at 40 characters. A label only.
function sanitizeName(raw) {
  return String(raw || '')
    .replace(/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 40)
}

function httpGetJson({ host, port, path, timeoutMs = PROBE_TIMEOUT_MS }) {
  return new Promise((resolve) => {
    const req = http.get({ host, port, path, timeout: timeoutMs, headers: { Accept: 'application/json' } }, (res) => {
      if (res.statusCode !== 200) {
        res.resume()
        return resolve(null)
      }
      let size = 0
      const chunks = []
      res.on('data', (c) => {
        size += c.length
        if (size > 16384) return req.destroy()
        chunks.push(c)
      })
      res.on('end', () => {
        try {
          resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')))
        } catch {
          resolve(null)
        }
      })
      res.on('error', () => resolve(null))
    })
    req.on('timeout', () => req.destroy())
    req.on('error', () => resolve(null))
  })
}

// production | staging | dev | unknown. The hub's `env` field is an unsigned label (like the display name); when an older
// hub does not send it, the port tells: 7866 is the staging hub, 7865 is probably the live one (still labelled unknown).
function envLabel(raw, port) {
  const v = String(raw || '').toLowerCase()
  if (v === 'production' || v === 'staging' || v === 'dev') return v
  return port === STAGING_PORT ? 'staging' : 'unknown'
}

// Probe one address. -> { name, words, wordsText, fingerprint, url, peer_hostname, pubkey, hub_id } or null
async function probeHub({ ip, hostname = '', port = DEFAULT_PORT, get = httpGetJson, nonce = crypto.randomBytes(16).toString('hex') }) {
  const body = await get({ host: ip, port, path: `/api/hub-identity?nonce=${nonce}` })
  if (!body || typeof body.pubkey !== 'string' || typeof body.sig !== 'string') return null
  const dialed = `${ip}:${port}`.toLowerCase()
  if (!verifyIdentitySignature(body.pubkey, body.sig, nonce, dialed, '')) return null // bad signature: dropped
  const words = wordsFor(body.pubkey)
  if (!words) return null
  return {
    port,
    address: `${ip}:${port}`,
    env: envLabel(body.env, port),
    name: sanitizeName(body.display_name) || (hostname ? `IRIS on ${sanitizeName(hostname)}` : 'IRIS'),
    words,
    wordsText: formatWords(words),
    fingerprint: hubFingerprint(body.pubkey),
    url: `ws://${ip}:${port}/ws`,
    peer_hostname: hostname,
    pubkey: body.pubkey,
    hub_id: typeof body.hub_id === 'string' ? body.hub_id.slice(0, 64) : '',
  }
}

async function mapLimit(items, limit, fn) {
  const out = new Array(items.length)
  let next = 0
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (next < items.length) {
      const i = next++
      out[i] = await fn(items[i])
    }
  })
  await Promise.all(workers)
  return out
}

// -> { tailscale: 'missing'|'signed_out'|'connected'|'error', hubs: [...], probed: n }
async function discoverHubs({ exec, get, port = DEFAULT_PORT, ports, includeLoopback = true, status } = {}) {
  const st = status || (await tailscaleStatus({ exec }))
  let tailscale = 'connected'
  if (st.missing) tailscale = 'missing'
  else if (st.error) tailscale = 'error'
  else if (st.BackendState !== 'Running') tailscale = 'signed_out'
  const targets = [...(includeLoopback ? [{ hostname: 'this PC', ip: '127.0.0.1' }] : []), ...(tailscale === 'connected' ? ownPeers(st) : [])]
  const probes = targets.flatMap((t) => (ports && ports.length ? ports : [port]).map((p) => ({ ...t, port: p })))
  const found = await mapLimit(probes, PROBE_CONCURRENCY, (t) => probeHub({ ...t, port: t.port, get }))
  const seen = new Set()
  const hubs = []
  for (const h of found) {
    if (!h || seen.has(`${h.pubkey}|${h.port}`)) continue // the same hub reached twice (loopback and its own Tailscale address)
    seen.add(`${h.pubkey}|${h.port}`)
    hubs.push(h)
  }
  return { tailscale, hubs, probed: probes.length }
}

module.exports = { STAGING_PORT, DEFAULT_PORT, envLabel, discoverHubs, probeHub, ownPeers, tailscaleStatus, tailscaleBin, sanitizeName, MAX_PEERS, PROBE_CONCURRENCY, PROBE_TIMEOUT_MS }
