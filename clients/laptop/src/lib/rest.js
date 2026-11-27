import { httpBase } from './config'
import { authHeaders } from './auth'

// REST helper. Never throws: returns { ok, status, data, missing, error }.
// 404 / 405 / 501 mean "this hub build has no such endpoint yet" and are
// reported as `missing` so views can render an empty state instead of crashing.
export const REST_TIMEOUT_MS = 10000

// Plain-language text for a failed call. Keeps the status number (views and tests match on it).
// "Too many failed attempts" (429 from the auth tarpit) is not a bug: this device sent wrong credentials too often.
export function isRateLimited(status, detail) {
  return status === 429 && /failed attempts|too many/i.test(String(detail || ''))
}

// '45' (seconds) or an HTTP date -> whole seconds, or null when absent/unusable.
export function retryAfterSeconds(header, now = Date.now()) {
  if (header == null || header === '') return null
  const n = Number(header)
  if (Number.isFinite(n)) return n >= 0 ? Math.ceil(n) : null
  const at = Date.parse(header)
  return Number.isFinite(at) ? Math.max(0, Math.ceil((at - now) / 1000)) : null
}

export function rateLimitCopy(retryAfter) {
  const wait = retryAfter ? (retryAfter >= 90 ? `${Math.ceil(retryAfter / 60)} minutes` : `${retryAfter} second${retryAfter === 1 ? '' : 's'}`) : 'a minute'
  return `Too many wrong tries from this device (429). Wait ${wait} and try again. If you keep seeing this, pair the device again under Settings, Devices & access.`
}

export function friendlyError(status, detail, retryAfter = null) {
  if (isRateLimited(status, detail)) return rateLimitCopy(retryAfter)
  if (status === 401) return 'This device is not signed in to the hub (401). Pair it again under Settings, Devices & access, or check hub_token.'
  if (status === 403) return `This device does not have permission for that (403)${detail && !/^HTTP/.test(detail) ? `: ${detail}` : ''}.`
  if (status === 408 || status === 504) return `The hub took too long to answer (${status}). Try again in a moment.`
  if (status >= 500) return `The hub hit an error (${status}). Try again; if it keeps happening, check the Log.`
  return detail || `HTTP ${status}`
}

// A timeout that still honours a caller's own AbortSignal.
function withTimeout(signal, ms) {
  const ctl = new AbortController()
  let timedOut = false
  const t = setTimeout(() => {
    timedOut = true
    ctl.abort()
  }, ms)
  if (signal) signal.addEventListener('abort', () => ctl.abort(), { once: true })
  return { signal: ctl.signal, timedOut: () => timedOut, done: () => clearTimeout(t) }
}

export async function api(path, { method = 'GET', body, signal } = {}) {
  const headers = await authHeaders()
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const guard = withTimeout(signal, REST_TIMEOUT_MS)
  try {
    const res = await fetch(httpBase() + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: guard.signal,
    })
    if ([404, 405, 501].includes(res.status)) {
      return { ok: false, status: res.status, data: null, missing: true, error: null }
    }
    let data = null
    try {
      data = await res.json()
    } catch {
      data = null
    }
    if (!res.ok) {
      const raw = data?.error || data?.detail
      const retryAfter = retryAfterSeconds(res.headers?.get?.('Retry-After'))
      return { ok: false, status: res.status, data, missing: false, retryAfter, error: friendlyError(res.status, typeof raw === 'string' ? raw : raw ? JSON.stringify(raw) : `HTTP ${res.status}`, retryAfter) }
    }
    return { ok: true, status: res.status, data, missing: false, error: null }
  } catch (err) {
    if (guard.timedOut()) return { ok: false, status: 0, data: null, missing: false, timeout: true, error: `The hub took too long to answer (over ${REST_TIMEOUT_MS / 1000}s). Try again in a moment.` }
    if (err?.name === 'AbortError') return { ok: false, status: 0, data: null, missing: false, error: 'aborted' }
    return { ok: false, status: 0, data: null, missing: false, error: 'Could not reach the hub. Check that it is running and this device is online.' }
  } finally {
    guard.done()
  }
}

// Plain-text GET (markdown/JSON exports). Never throws: { ok, text, missing, error }.
export async function apiText(path, { signal } = {}) {
  const headers = await authHeaders()
  try {
    const res = await fetch(httpBase() + path, { headers, signal })
    const text = await res.text()
    if ([404, 405, 501].includes(res.status)) return { ok: false, text: "", missing: true, error: null }
    if (!res.ok) return { ok: false, text: "", missing: false, error: `HTTP ${res.status}` }
    return { ok: true, text, missing: false, error: null }
  } catch (err) {
    return { ok: false, text: "", missing: false, error: err?.message || "Network error" }
  }
}
