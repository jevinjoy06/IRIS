// OAuth 2.0 device-authorization client for the Electron main process (RFC 8628).
// Pure logic with injected fetch / store / clock so it is testable without Electron
// (test/oauth.test.mjs). main.js wires the real safeStorage-backed store.
//
// The renderer never sees the refresh token: it asks main for a short-lived access
// token (iris:oauth-token). Refresh tokens rotate, so refreshes are serialized and the
// new token is persisted BEFORE it is used (a lost rotation would look like theft and
// make the hub revoke the grant).
'use strict'

const crypto = require('crypto')
const DEVICE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code'
const REFRESH_MARGIN_MS = 60_000
const HELPER_CLIENT_IDS = ['iris-agent', 'iris-voice']

class OAuthError extends Error {
  constructor(message, { revoked = false, code = null } = {}) {
    super(message)
    this.name = 'OAuthError'
    this.revoked = revoked
    this.code = code
  }
}

// SA2-03: the hub answered 421 {code:'host_not_allowed'}: it does not recognise the address this device dials it by. Not a
// credential problem: the grant is kept, and the owner is told exactly what to change.
function hostRefusedMessage(base, body) {
  const said = body && typeof body.error_description === 'string' ? body.error_description.slice(0, 300) : ''
  let host = base
  try {
    host = new URL(base).host
  } catch {
    /* keep base */
  }
  return said || `the hub doesn't recognise the address ${host}; add it to IRIS_ALLOWED_HOSTS on the hub (comma separated, then restart it) or connect with the hub's IP address or Tailscale name instead`
}

function isHostRefused(status, body) {
  return status === 421 && Boolean(body) && body.code === 'host_not_allowed'
}

function httpBase(hubUrl) {
  const u = new URL(hubUrl)
  const scheme = u.protocol === 'wss:' || u.protocol === 'https:' ? 'https:' : 'http:'
  return `${scheme}//${u.host}`
}

class OAuthSession {
  constructor({
    hubUrl,
    deviceName,
    store,
    fetchImpl = globalThis.fetch,
    now = Date.now,
    sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
    onPrompt = () => {},
    openUrl = () => {},
    scope = 'client admin',
    clientId = 'iris-client',
    localOwner = false,
    localSecret = () => null,
    localHubKey = () => null,
    insecure = false,
  }) {
    this.insecure = Boolean(insecure) // allow plaintext ws:// to a public address (never the default)
    this.base = httpBase(hubUrl)
    this.deviceName = String(deviceName || 'IRIS app').slice(0, 64)
    this.store = store
    this.fetch = fetchImpl
    this.now = now
    this.sleep = sleep
    this.onPrompt = onPrompt
    this.openUrl = openUrl
    this.scope = scope
    this.clientId = clientId
    this.access = null
    this.expiresAt = 0
    this.chain = Promise.resolve()
    this.pairing = false
    // true: this app runs on the hub machine itself, so with no saved credential it asks the hub for its own grant
    // (POST /api/oauth/local_grant, accepted only from loopback with no proxy headers and no browser origin).
    this.localOwner = Boolean(localOwner)
    this.localHubKey = localHubKey // () => the hub's public key from hub_signing.pub in the same owner-only data dir
    this.localSecret = localSecret // () => the hub's owner-only local_owner.key contents, readable only by this OS user
  }

  hasCredential() {
    const saved = this.store.load()
    return Boolean(saved && saved.refresh_token)
  }

  status() {
    const saved = this.store.load() || {}
    // proofKey: this device's own revocable key for the hub identity challenge (not a credential for the hub's API)
    return { signedIn: this.hasCredential(), pairing: this.pairing, grantId: saved.grant_id || null, proofKey: saved.proof_key || null, lastError: this.lastError || null }
  }

  // SA-AUTH-05: the plaintext rule on EVERY credential send and every connect, not only while pairing. A hub_url edited later
  // (or a pairing done with the insecure option) can never make a refresh token or an access token cross a public network in
  // the clear unless THIS session was built with insecure on.
  assertTransport() {
    checkHubUrl(this.base.replace(/^http/, 'ws') + '/ws', this.insecure)
  }

  // One caller at a time: concurrent refreshes would replay a rotated token.
  getAccessToken() {
    const run = this.chain.then(() => {
      this.assertTransport()
      return this._getAccessToken()
    })
    this.chain = run.catch(() => {})
    return run
  }

  invalidate() {
    this.access = null
    this.expiresAt = 0
  }

  // Every connection: the hub must still be the one whose public key this device pinned at pairing (at most once a
  // minute). A different key is refused with a loud explanation; the credential is kept so re-pairing is deliberate.
  async _checkPinnedKey(pinned) {
    if (!pinned) return
    if (this.now() - (this.pinChecked || -Infinity) < 60_000) return
    let ident
    try {
      ident = await this.verifiedIdentity('conn')
    } catch (err) {
      if (err.code === 'identity_unreachable') throw new OAuthError(`cannot reach the hub to verify its identity: ${err.message}`, { code: 'network' })
      throw new OAuthError(`refusing to connect: the hub's identity could not be verified against the pinned key (${err.message}). If you rotated the hub key, re-pair this device (Settings, or python clients/laptop/main.py --pair).`, { code: 'hub_key_changed' })
    }
    if (ident.pubkey !== pinned) {
      throw new OAuthError(`${keyChangedBanner(hubFingerprint(ident.pubkey), hubFingerprint(pinned))} Refusing to connect. If you did rotate it, re-pair this device and type RE-PIN when asked; otherwise do NOT pair, and check the hub address and your network.`, { code: 'hub_key_changed' })
    }
    this.pinChecked = this.now()
  }

  async _getAccessToken() {
    await this._checkPinnedKey((this.store.load() || {}).hub_key)
    if (this.access && this.now() < this.expiresAt - REFRESH_MARGIN_MS) return this.access
    const saved = this.store.load()
    if (saved && saved.refresh_token) {
      try {
        return await this._refresh(saved.refresh_token)
      } catch (err) {
        if (!(err instanceof OAuthError && err.revoked)) throw err // hub unreachable: keep the credential
        this.store.clear() // revoked / reuse-detected / expired: pair again
      }
    }
    if (this.localOwner) return this._localGrant()
    return this._deviceFlow()
  }

  // The extra grants a pairing returned (agent, voice), handed out ONCE: the caller passes them straight to the helpers'
  // stdin (lib/helpers.js) and this session forgets them. They are never written to disk by the app.
  takeAlsoGrants() {
    const out = this.alsoGrants || {}
    this.alsoGrants = null
    return out
  }

  async _postJson(path, body, headers = {}) {
    this.assertTransport()
    let res
    try {
      res = await this.fetch(this.base + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json', ...headers },
        body: JSON.stringify(body),
      })
    } catch (err) {
      throw new OAuthError(`cannot reach the hub at ${this.base}: ${err.message}`, { code: 'network' })
    }
    let out = {}
    try {
      out = await res.json()
    } catch {
      out = {}
    }
    if (isHostRefused(res.status, out)) return this._hostRefused(out)
    return { status: res.status, body: out }
  }

  _hostRefused(body) {
    const message = hostRefusedMessage(this.base, body)
    this.lastError = { code: 'host_not_allowed', message }
    throw new OAuthError(message, { code: 'host_not_allowed' })
  }

  // The hub machine's own app: no code, no typing. The hub decides (loopback only); this just asks.
  async _localGrant() {
    const secret = this.localSecret()
    if (!secret) throw new OAuthError("cannot read the hub's owner key file (local_owner.key) as this user: start the hub once from this account, or pair with a code from Settings > Pair a device", { code: 'no_local_key' })
    // never hand the owner-only secret to whatever is listening on the port: it must be THE hub whose key file sits in
    // this account's data dir (signed identity, bound to the host we dialed)
    const expectedKey = this.localHubKey()
    if (!expectedKey) throw new OAuthError("cannot read the hub's public key file (hub_signing.pub) as this user, so the local owner key was not sent", { code: 'no_local_hub_key' })
    const ident = await this.verifiedIdentity()
    if (ident.pubkey !== expectedKey) throw new OAuthError('the service on this port is not the hub installed for this user (key mismatch), so the local owner key was not sent', { code: 'hub_mismatch' })
    const { status, body } = await this._postJson('/api/oauth/local_grant', { device_name: this.deviceName, platform: process.platform, scope: this.scope }, { 'X-IRIS-Local': secret })
    if (status === 200 && body.access_token) return this._take(body)
    if (status === 404 || status === 405) throw new OAuthError('this hub does not support pairing yet: update and restart the hub', { code: 'hub_no_oauth' })
    throw new OAuthError(`the hub did not accept this app as its own local app (${body.error || body.detail || status})`, { code: body.error || 'local_grant_refused' })
  }

  // Redeem the one-time code from the hub's Settings -> Devices & access -> Pair a device window.
  // Saves the same kind of per-device credential the device flow produces; the owner token never reaches this machine.
  // The hub's public key, proven by a fresh Ed25519 signature over (nonce | the host WE dialed | "pair"). Throws when the
  // hub is unreachable or the signature does not verify: no pairing code is ever sent on an unverified hub.
  async verifiedIdentity(chan = 'pair') {
    const nonce = crypto.randomBytes(16).toString('hex')
    let body = {}
    let status = 0
    try {
      const res = await this.fetch(`${this.base}/api/hub-identity?nonce=${nonce}&chan=${chan}`, { headers: { Accept: 'application/json' } })
      status = res.status
      body = status === 200 ? await res.json() : {}
    } catch (err) {
      throw new OAuthError(`cannot verify which hub this is, so no code was sent: ${err.message}`, { code: 'identity_unreachable' })
    }
    if (status === 429) {
      throw new OAuthError('the hub is answering identity checks too quickly from this computer, so no code was sent: wait about 10 seconds and try the same code again', { code: 'identity_rate_limited' })
    }
    if (status !== 200 || !body || typeof body.pubkey !== 'string' || typeof body.sig2 !== 'string' || body.sas !== 1) {
      throw new OAuthError('this hub did not prove the six-word safety check (no sig2 over sas=1: it is out of date, or something is rewriting its answer), so no code was sent: update the hub and try again', { code: 'identity_unsigned' })
    }
    // sig2 (v2) signs the safety-word scheme too. No fallback to the v1 sig, to a missing/0 sas or to the four public words: that fallback IS the downgrade.
    if (!verifyIdentityBody(body, nonce, signedHost(this.base), chan)) {
      throw new OAuthError('the hub identity signature (sig2) did not verify (wrong host, replayed, forged, or the safety-word scheme was tampered with); no code was sent', { code: 'identity_bad_signature' })
    }
    return { pubkey: body.pubkey, hubId: typeof body.hub_id === 'string' ? body.hub_id : null, sas: true, displayName: cleanLabel(body.display_name) }
  }

  async _revokeAll(body) {
    let ok = true
    const tokens = [body.refresh_token, ...Object.values(body.also || {}).map((v) => v && v.refresh_token)].filter(Boolean)
    for (const token of tokens) {
      try {
        const r = await this._post('/oauth/revoke', { token })
        ok = ok && r.status === 200
      } catch {
        ok = false
      }
    }
    return ok
  }

  // expectKey: the QR's k= (the hub's public key). Without it the caller must have shown the fingerprint and got a yes
  // (confirmedKey). The hub's signed identity is checked BEFORE the code is sent.
  async pairWithCode(rawCode, { expectKey = null, confirmedKey = null, expectHubId = null, previousKey = null, confirmedChange = false, also = [] } = {}) {
    const code = parsePairInput(rawCode, { insecure: true }).code // only the code is wanted here; the hub URL was checked by the caller
    if (!code) throw new OAuthError('that does not look like a pairing code (8 letters, like BCDF-GHJK)', { code: 'bad_code' })
    checkHubUrl(this.base.replace(/^http/, 'ws') + '/ws', this.insecure)
    // R4-03c: the same code may also give this PC's device agent and voice their own grants. Only those two ids; anything
    // else is refused here, before a code is spent.
    if (!Array.isArray(also) || also.some((id) => !HELPER_CLIENT_IDS.includes(id)) || new Set(also).size !== also.length) {
      throw new OAuthError('internal: only the device agent and voice can ride along with a pairing', { code: 'bad_also' })
    }
    const pin = expectKey || confirmedKey || previousKey
    if (!pin) throw new OAuthError("refusing to pair without checking which hub this is: scan the QR (it pins the hub's key) or confirm the hub fingerprint", { code: 'no_pin' })
    const run = this.chain.then(async () => {
      const ident = await this.verifiedIdentity()
      if (previousKey && ident.pubkey !== previousKey) {
        // this device already pinned a DIFFERENT key for this hub: a rotation or an impostor. Even a matching QR is not
        // enough; the owner must type RE-PIN (confirmedChange) before the new key is accepted.
        const e = new OAuthError(`${keyChangedBanner(hubFingerprint(ident.pubkey), hubFingerprint(previousKey))} No code was sent and the old pin was kept.`, { code: 'key_changed' })
        e.oldFingerprint = hubFingerprint(previousKey)
        e.newFingerprint = hubFingerprint(ident.pubkey)
        if (!(confirmedChange && (!expectKey || expectKey === ident.pubkey) && (!confirmedKey || confirmedKey === ident.pubkey))) throw e
      } else if (ident.pubkey !== pin) {
        throw new OAuthError('this is not the hub the code came from (hub key mismatch); no code was sent', { code: 'hub_mismatch' })
      }
      const { status, body } = await this._postJson('/oauth/pair/redeem', { code, device_name: this.deviceName, platform: process.platform, client_id: this.clientId, ...(also.length ? { also } : {}) })
      if (status === 404 || status === 405) throw new OAuthError('this hub does not support pairing by code yet: update and restart the hub', { code: 'hub_no_oauth' })
      if (status === 200 && body.access_token) {
        if ((expectHubId && body.hub_id !== expectHubId) || (ident.hubId && body.hub_id !== ident.hubId)) {
          // the hub that took the code is not the one that was verified: revoke the grant and keep nothing
          const revoked = await this._revokeAll(body)
          throw new OAuthError(
            `the hub that took the code is not the one that was verified (hub id mismatch); nothing was stored. ${revoked ? `The grant it created on ${this.base} was revoked.` : `WARNING: could not revoke the grant it created on ${this.base}: open that hub's Settings > Devices & access and revoke this device yourself.`}`,
            { code: 'hub_mismatch' },
          )
        }
        this.hubId = body.hub_id
        this.hubKey = ident.pubkey
        this.alsoGrants = body.also && typeof body.also === 'object' ? body.also : {}
        return this._take({ ...body, hub_id: body.hub_id })
      }
      if (body.error === 'invalid_grant') throw new OAuthError('that code was not accepted: it expired (5 minutes), was already used, or the Pair a device window on the hub was closed. Open it again for a new code.', { code: 'invalid_grant' })
      if (body.error === 'slow_down' || status === 429) {
        // the hub never locks out the right code; it only queues attempts per address, so this means "still checking an earlier try"
        const wait = Math.max(1, Math.min(60, Number(body.retry_after) || 5))
        const e = new OAuthError(`the hub is still checking an earlier try from this address; wait ${wait} seconds and try the same code again (it has not been used up)`, { code: 'slow_down' })
        e.retryAfter = wait
        throw e
      }
      throw new OAuthError(`pairing failed: ${body.error || status}`, { code: body.error })
    })
    this.chain = run.catch(() => {})
    return run
  }

  async _post(path, form) {
    this.assertTransport()
    let res
    try {
      res = await this.fetch(this.base + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded', Accept: 'application/json' },
        body: new URLSearchParams(form).toString(),
      })
    } catch (err) {
      throw new OAuthError(`cannot reach the hub at ${this.base}: ${err.message}`, { code: 'network' })
    }
    let body = {}
    try {
      body = await res.json()
    } catch {
      body = {}
    }
    if (isHostRefused(res.status, body)) return this._hostRefused(body)
    return { status: res.status, body }
  }

  _take(tok) {
    this.store.save({ refresh_token: tok.refresh_token, grant_id: tok.grant_id || null, hub: this.base, proof_key: tok.proof_key || null, hub_id: tok.hub_id || this.hubId || (this.store.load() || {}).hub_id || null, hub_key: this.hubKey || (this.store.load() || {}).hub_key || null })
    this.lastError = null
    this.access = tok.access_token
    this.expiresAt = this.now() + Number(tok.expires_in || 900) * 1000
    return this.access
  }

  async _refresh(refreshToken) {
    const { status, body } = await this._post('/oauth/token', { grant_type: 'refresh_token', refresh_token: refreshToken })
    if (status === 200 && body.access_token) return this._take(body)
    throw new OAuthError(`refresh failed: ${body.error || status}`, { revoked: body.error === 'invalid_grant', code: body.error })
  }

  async _deviceFlow() {
    this.pairing = true
    try {
      for (let attempt = 0; attempt < 3; attempt += 1) {
        const form = { client_id: this.clientId, device_name: this.deviceName, scope: this.scope }
        const { status, body: auth } = await this._post('/oauth/device_authorization', form)
        if (status === 404 || status === 405) {
          throw new OAuthError('this hub does not support OAuth pairing yet: update/restart the hub (git checkout feat/iris-autonomy && npm run hub), then re-run', { code: 'hub_no_oauth' })
        }
        if (status !== 200) throw new OAuthError(`the hub refused the pairing request: ${auth.error || status}`, { code: auth.error })
        this.onPrompt({
          userCode: auth.user_code,
          verificationUri: auth.verification_uri,
          verificationUriComplete: auth.verification_uri_complete || auth.verification_uri,
          expiresIn: auth.expires_in,
        })
        try {
          this.openUrl(auth.verification_uri_complete || auth.verification_uri)
        } catch {
          /* no browser available: the on-screen code is enough */
        }
        let interval = Number(auth.interval || 5) * 1000
        const deadline = this.now() + Number(auth.expires_in || 600) * 1000
        for (;;) {
          await this.sleep(interval)
          const r = await this._post('/oauth/token', { grant_type: DEVICE_GRANT, device_code: auth.device_code, client_id: this.clientId })
          if (r.status === 200 && r.body.access_token) {
            this.onPrompt(null)
            return this._take(r.body)
          }
          const err = r.body.error
          if (err === 'authorization_pending') {
            if (this.now() > deadline + interval) break
            continue
          }
          if (err === 'slow_down') {
            interval = Number(r.body.interval || interval / 1000 + 5) * 1000
            continue
          }
          if (err === 'expired_token') break
          this.onPrompt(null)
          if (err === 'access_denied') throw new OAuthError('the owner denied this device', { code: err })
          throw new OAuthError(`pairing failed: ${err || r.status}`, { code: err })
        }
      }
      this.onPrompt(null)
      throw new OAuthError('the pairing code expired three times without approval', { code: 'expired_token' })
    } finally {
      this.pairing = false
    }
  }

  async logout() {
    const saved = this.store.load()
    if (saved && saved.refresh_token) {
      try {
        await this._post('/oauth/revoke', { token: saved.refresh_token })
      } catch {
        /* offline: still forget it locally */
      }
    }
    this.store.clear()
    this.invalidate()
  }
}

const CODE_RE = /(?<![A-Za-z0-9.])[BCDFGHJKLMNPQRSTVWXZ]{4}[\s-]?[BCDFGHJKLMNPQRSTVWXZ]{4}(?![A-Za-z0-9.])/i

// 'BCDF-GHJK', 'bcdf ghjk', '100.64.0.2 BCDF-GHJK' or the QR payload 'iris://pair?hub=...&code=...'
// -> { hubUrl: 'ws://100.64.0.2:7865/ws' | null, code: 'BCDFGHJK' | null }
// (scheme, host) parsed by hand, identically to oauth_client.url_host (shared fixture tests/data/hub_host_cases.json):
// userinfo dropped (host = after the LAST '@'), IPv6 brackets removed, port and one trailing dot removed, lower-cased.
// The WHATWG URL parser is deliberately NOT used for this decision: it rewrites 2130706433 / 0x7f.1 into 127.0.0.1.
function urlHost(url) {
  const m = /^([A-Za-z][A-Za-z0-9+.-]*):\/\/(.*)$/s.exec(String(url || '').trim())
  if (!m) return { scheme: '', host: '' }
  let authority = m[2].split(/[/?#]/, 1)[0]
  authority = authority.slice(authority.lastIndexOf('@') + 1)
  let host
  if (authority.startsWith('[')) host = authority.slice(1, authority.includes(']') ? authority.indexOf(']') : undefined)
  else host = /:\d*$/.test(authority) ? authority.slice(0, authority.lastIndexOf(':')) : authority
  host = host.toLowerCase()
  if (host.endsWith('.') && !host.endsWith('..')) host = host.slice(0, -1)
  return { scheme: m[1].toLowerCase(), host }
}

const IPV4 = /^(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})$/
const TSNET_LABEL = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?$/

// loopback (exactly localhost, 127.0.0.0/8 dotted-quad, ::1), Tailscale (100.64.0.0/10 dotted-quad, fd7a:115c:a1e0::/48)
// or <name>.ts.net. A hostname is never loopback except 'localhost'; numeric shortcuts and non-ASCII names are refused.
function hostIsPrivatePath(host) {
  const h = String(host || '')
  if (/[^\x00-\x7f]/.test(h)) return false
  if (h === 'localhost') return true
  const m = IPV4.exec(h)
  if (m) {
    const o = m.slice(1).map(Number)
    if (o.some((x) => x > 255)) return false
    return o[0] === 127 || (o[0] === 100 && o[1] >= 64 && o[1] <= 127)
  }
  if (h.includes(':')) return h === '::1' || h === '0:0:0:0:0:0:0:1' || h.startsWith('fd7a:115c:a1e0:')
  const labels = h.split('.')
  return labels.length >= 3 && labels[labels.length - 2] === 'ts' && labels[labels.length - 1] === 'net' && labels.slice(0, -2).every((x) => TSNET_LABEL.test(x))
}

function checkHubUrl(url, insecure = false) {
  const { scheme, host } = urlHost(url)
  if (scheme === 'wss' || scheme === 'https' || insecure) return
  if ((scheme !== 'ws' && scheme !== 'http') || !hostIsPrivatePath(host)) {
    throw new OAuthError(`refusing to pair over plaintext ${scheme || '?'}:// to ${host || '?'}: it is not this machine, a Tailscale address (100.64.0.0/10) or a *.ts.net name, so anyone on the path could read the credential. Use the hub's Tailscale address, or turn on the insecure option if you really are on a network you trust.`, { code: 'insecure_hub' })
  }
}

function b64uDecode(text) {
  return Buffer.from(String(text).replace(/-/g, '+').replace(/_/g, '/'), 'base64')
}

// 12 hex chars of SHA-256(hub public key) in groups of four: what the hub's Pair a device window shows
function hubFingerprint(pubkeyB64) {
  const h = crypto.createHash('sha256').update(b64uDecode(pubkeyB64)).digest('hex').slice(0, 12).toUpperCase()
  return `${h.slice(0, 4)}-${h.slice(4, 8)}-${h.slice(8)}`
}

// the host string the hub signs: the dialed host:port, lower-case, default :443/:80 dropped (== hub_key.message / oauth_client._signed_host)
function signedHost(url) {
  let authority = String(url).replace(/^[A-Za-z][A-Za-z0-9+.-]*:\/\//, '').split(/[/?#]/, 1)[0]
  authority = authority.slice(authority.lastIndexOf('@') + 1).toLowerCase()
  for (const suffix of [':443', ':80']) if (authority.endsWith(suffix)) return authority.slice(0, -suffix.length)
  return authority
}

const REPIN_PHRASE = 'RE-PIN'

function keyChangedBanner(newFp, oldFp) {
  return `HUB KEY CHANGED: the hub is presenting a different identity key (fingerprint ${newFp}) than the one this device pinned when it paired (fingerprint ${oldFp}). This can be a legitimate key rotation on the hub ('python -m hub keys rotate') OR someone impersonating your hub. Do not continue unless YOU rotated the key.`
}

const SPKI_ED25519 = Buffer.from('302a300506032b6570032100', 'hex')

function verifyIdentitySignature(pubkeyB64, sigB64, nonce, host, chan) {
  try {
    const raw = b64uDecode(pubkeyB64)
    if (raw.length !== 32) return false
    const key = crypto.createPublicKey({ key: Buffer.concat([SPKI_ED25519, raw]), format: 'der', type: 'spki' })
    return crypto.verify(null, Buffer.from(['iris-hub-key-v1', nonce, host, chan].join('|')), key, b64uDecode(sigB64))
  } catch {
    return false
  }
}

function normalizeHubUrl(text, insecure = false) {
  let raw = String(text || '').trim().replace(/^["']|["']$/g, '')
  if (!raw) return null
  if (!raw.includes('://')) raw = `ws://${raw}`
  let out
  try {
    const u = new URL(raw)
    if (!u.hostname) return null
    const secure = u.protocol === 'wss:' || u.protocol === 'https:'
    const port = u.port || (secure ? '' : '7865')
    out = `${secure ? 'wss' : 'ws'}://${u.hostname}${port ? `:${port}` : ''}/ws`
  } catch {
    return null
  }
  checkHubUrl(out, insecure) // throws OAuthError(insecure_hub) for plaintext to a public address
  return out
}

function parsePairInput(text, { insecure = false } = {}) {
  const raw = String(text || '').trim()
  if (/^iris:\/\//i.test(raw)) {
    let q
    try {
      q = new URL(raw).searchParams
    } catch {
      return { hubUrl: null, code: null, hubId: null, key: null }
    }
    const code = (q.get('code') || '').replace(/[\s-]/g, '').toUpperCase()
    const h = q.get('h')
    const k = q.get('k')
    return {
      key: k && /^[A-Za-z0-9_-]{43}$/.test(k) ? k : null,
      hubUrl: q.get('hub') ? normalizeHubUrl(q.get('hub'), insecure) : null, // throws for a plaintext public address
      code: /^[BCDFGHJKLMNPQRSTVWXZ]{8}$/.test(code) ? code : null,
      hubId: h && /^[A-Za-z0-9_.:-]{8,128}$/.test(h) ? h : null,
    }
  }
  const m = CODE_RE.exec(raw)
  const code = m ? m[0].replace(/[\s-]/g, '').toUpperCase() : null
  const rest = m ? `${raw.slice(0, m.index)} ${raw.slice(m.index + m[0].length)}`.trim() : raw
  if (!code) return { hubUrl: null, code: null, hubId: null, key: null }
  return { hubUrl: rest ? normalizeHubUrl(rest.split(/\s+/)[0], insecure) : null, code, hubId: null, key: null }
}

// The decision both clients share (tests/data/identity_decision_cases.json, == oauth_client.verify_identity_body): true ONLY for
// a valid sig2 over sas=1 whose unsigned `sas` field agrees (=== 1). Missing/0/"1" sas, v1-only sig, sig2 over sas=0, wrong
// host/nonce/channel or a malformed key are all refusals. Never a fallback to the four public words (SA-AUTH-04).
function verifyIdentityBody(body, nonce, host, chan) {
  if (!body || typeof body !== 'object') return false
  if (typeof body.pubkey !== 'string' || typeof body.sig2 !== 'string' || body.sas !== 1) return false
  return verifyIdentitySignatureV2(body.pubkey, body.sig2, nonce, host, chan)
}

// a hub-chosen name for display only (never signed, never trusted)
function cleanLabel(v) {
  return typeof v === 'string' ? v.replace(/[^\x20-\x7e]|[<>"'`&]/g, '').slice(0, 40).trim() : ''
}

module.exports = { verifyIdentityBody, verifyIdentitySignatureV2, OAuthSession, OAuthError, httpBase, DEVICE_GRANT, parsePairInput, normalizeHubUrl, checkHubUrl, hubFingerprint, hostIsPrivatePath, verifyIdentitySignature, signedHost, urlHost, REPIN_PHRASE, keyChangedBanner }

// v2 identity signature: the same fields plus the safety-word scheme ("sas=1": six per-pairing words), under a different
// prefix so a v1 signature can never validate as v2 (== hub_key.message_v2)
function verifyIdentitySignatureV2(pubkeyB64, sigB64, nonce, host, chan) {
  try {
    const raw = b64uDecode(pubkeyB64)
    if (raw.length !== 32) return false
    const key = crypto.createPublicKey({ key: Buffer.concat([SPKI_ED25519, raw]), format: 'der', type: 'spki' })
    return crypto.verify(null, Buffer.from(['iris-hub-key-v2', nonce, host, chan, 'sas=1'].join('|')), key, b64uDecode(sigB64))
  } catch {
    return false
  }
}
