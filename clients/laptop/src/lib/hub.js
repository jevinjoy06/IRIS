import { config } from './config'
import { choose, httpProbeFactory } from './endpoints'
import { currentToken, invalidateToken, oauthEnabled, currentProof } from './auth'
import { inferType } from './autonomy'

// Single WebSocket client for the IRIS hub.
//  - auth frame first (and ?token= on the URL), then register_device, then subscribe
//  - exponential backoff reconnect with jitter
//  - typed dispatch: handlers are registered per message type; every message
//    also reaches '*' handlers, and unknown types are otherwise ignored.
// 'oauth': device-approval cards (admin only; the hub drops it otherwise). 'autonomy'/'goals' exist today; the other
// refresh topics are listed up front and ignored by a hub that does not know them yet.
const TOPICS = ['activity', 'signals', 'devices', 'state', 'proactive', 'oauth', 'autonomy', 'goals', 'approvals', 'digest', 'quarantine', 'undo', 'side_effects']
const RENEW_CHECK_MS = 60_000
const BACKOFF = [500, 1000, 2000, 4000, 8000, 15000]
// Retrying a refused token or origin faster than this only feeds the hub's tarpit.
const REFUSED_RETRY_MS = { 4401: 30000, 4403: 30000, 4429: 60000 }

export class HubClient {
  constructor() {
    this.ws = null
    this.handlers = new Map()
    this.attempt = 0
    this.timer = null
    this.closedByUser = false
    this.lastCloseCode = null
    this.connecting = false
    this.token = ''
    this.renewTimer = null
    this.endpoint = null // sticky ladder rung (R3-09)
  }

  on(type, fn) {
    if (!this.handlers.has(type)) this.handlers.set(type, new Set())
    this.handlers.get(type).add(fn)
    return () => this.handlers.get(type)?.delete(fn)
  }

  _emit(type, msg) {
    for (const key of [type, '*']) {
      const hs = this.handlers.get(key)
      if (!hs) continue
      for (const h of hs) {
        try {
          h(msg)
        } catch (err) {
          console.error('[hub] handler error', type, err)
        }
      }
    }
  }

  get open() {
    return this.ws?.readyState === WebSocket.OPEN
  }

  url() {
    // The token goes only in the first `auth` frame (see onopen), never in the
    // URL, where it would land in proxy/access logs and browser history.
    return this.endpoint || config.hubUrl
  }

  // R3-09: with hubUrls configured, probe every rung in parallel (policy first, so the token
  // never reaches a refused rung) and keep the sticky one while it still passes. Without
  // hubUrls the legacy single hubUrl is used as before.
  async _pickEndpoint(token) {
    if (!config.hubUrls) return config.hubUrl
    const { url, refused } = await choose(config, httpProbeFactory(token, { proof: await currentProof() }), this.endpoint)
    for (const [u, why] of Object.entries(refused)) console.warn('[hub] endpoint refused', u, why)
    this.endpoint = url
    return url
  }

  connect() {
    this.closedByUser = false
    clearTimeout(this.timer)
    if (this.ws && this.ws.readyState <= WebSocket.OPEN) return
    if (this.connecting) return
    if (!oauthEnabled()) return this._open(config.hubToken)
    // OAuth: get an access token first (may wait for the user to approve this device), then open.
    this.connecting = true
    currentToken()
      .then((tok) => {
        this.connecting = false
        if (this.closedByUser) return
        if (!tok) return this._schedule() // pairing failed or hub unreachable: back off and retry
        this._open(tok)
      })
      .catch(() => {
        this.connecting = false
        this._schedule()
      })
  }

  async _open(token) {
    this.token = token
    if (config.hubUrls) {
      this.connecting = true
      const url = await this._pickEndpoint(token).catch(() => null)
      this.connecting = false
      if (this.closedByUser) return
      if (!url) return this._schedule() // no rung passed: back off and retry
    }
    let ws
    try {
      ws = new WebSocket(this.url())
    } catch (err) {
      console.error('[hub] bad url', err)
      this._schedule()
      return
    }
    this.ws = ws
    ws.onopen = () => {
      this.attempt = 0
      // Contract: auth is the first frame, then everything else.
      if (token) this.send({ type: 'auth', token })
      this._startRenewal()
      this.send({
        type: 'register_device',
        device_id: config.hostname,
        device_name: config.deviceName,
      })
      // Conversation continuity: join the hub's live thread (or the one picked in
      // the Conversations view before this reconnect). Old hubs ignore the frame.
      this.send({ type: 'hello', ...(this.resume ? { resume: this.resume } : {}) })
      this.resume = null
      this.send({ type: 'subscribe', topics: TOPICS })
      this._emit('__open', { type: '__open' })
    }
    ws.onmessage = (event) => {
      let msg
      try {
        msg = JSON.parse(event.data)
      } catch {
        return
      }
      const type = inferType(msg) // bus payloads may lack `type`; autonomy.js infers it from the shape
      if (type) this._emit(type, msg)
    }
    ws.onerror = () => {
      try {
        ws.close()
      } catch {
        /* already closing */
      }
    }
    ws.onclose = (ev) => {
      if (this.ws === ws) this.ws = null
      clearInterval(this.renewTimer)
      this.lastCloseCode = ev?.code ?? null
      if (this.lastCloseCode === 4401) invalidateToken() // revoked / expired: next connect refreshes or re-pairs
      this._emit('__close', { type: '__close', code: this.lastCloseCode })
      if (!this.closedByUser) this._schedule()
    }
  }

  // Access tokens last ~15 min; send a fresh one in-band so the socket (and any turn in flight)
  // survives the rollover. The hub ignores a token for a different grant.
  _startRenewal() {
    clearInterval(this.renewTimer)
    if (!oauthEnabled()) return
    this.renewTimer = setInterval(async () => {
      const tok = await currentToken()
      if (tok && tok !== this.token && this.open) {
        this.token = tok
        this.send({ type: 'auth', token: tok })
      }
    }, RENEW_CHECK_MS)
  }

  _schedule() {
    const refused = REFUSED_RETRY_MS[this.lastCloseCode]
    const base = refused ?? BACKOFF[Math.min(this.attempt, BACKOFF.length - 1)]
    this.attempt += 1
    const delay = Math.round(base * (0.8 + Math.random() * 0.4))
    this._emit('__retry', { type: '__retry', at: Date.now() + delay })
    this.timer = setTimeout(() => this.connect(), delay)
  }

  reconnectNow() {
    clearTimeout(this.timer)
    this.attempt = 0
    this._emit('__retry', { type: '__retry', at: null })
    if (this.ws) {
      const old = this.ws
      old.onclose = null
      old.close()
      this.ws = null
      this._emit('__close', { type: '__close' })
    }
    this.connect()
  }

  close() {
    this.closedByUser = true
    clearTimeout(this.timer)
    clearInterval(this.renewTimer)
    this.ws?.close()
  }

  send(obj) {
    if (!this.open) return false
    this.ws.send(JSON.stringify(obj))
    return true
  }
}
