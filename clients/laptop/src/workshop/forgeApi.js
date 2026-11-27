// REST for the Tool Workshop (hub/forge/api.py). Every call carries the bearer credential through lib/rest.js and never
// throws: the result is { ok, status, data, missing, error }. Nothing here decides what is allowed; the hub does.
import { api } from '../lib/rest'
import { httpBase } from '../lib/config'
import { authHeaders } from '../lib/auth'

const enc = encodeURIComponent
const P = '/api/forge'
const reasonField = (r) => (typeof r === 'string' && r.trim() ? { reason: r.trim().slice(0, 200) } : {})

export const forge = {
  status: () => api(`${P}/status`),
  tools: () => api(`${P}/tools`),
  tool: (name, { hash, runTests = false } = {}) => api(`${P}/tools/${enc(name)}${hash || runTests ? `?${new URLSearchParams({ ...(hash ? { hash } : {}), ...(runTests ? { run_tests: '1' } : {}) })}` : ''}`),
  // Opens (or returns the open) server-side review card for this exact version and step. POST: a prefetch or a stray GET
  // cannot be what shows it. The reply carries `server_now` (hub clock) which the countdown uses when present.
  card: (name, hash, to) => api(`${P}/tools/${enc(name)}/card`, { method: 'POST', body: { hash, ...(to ? { to } : {}) } }),
  approve: (name, body) => api(`${P}/tools/${enc(name)}/approve`, { method: 'POST', body }),
  // `reason` is an optional owner note (the hub sanitises it and keeps it in the audit event, max 200 characters).
  reject: (name, hash, reason) => api(`${P}/tools/${enc(name)}/reject`, { method: 'POST', body: { hash, ...reasonField(reason) } }),
  retire: (name, hash, reason) => api(`${P}/tools/${enc(name)}/retire`, { method: 'POST', body: { hash, ...reasonField(reason) } }),
  demote: (name, hash, to, reason) => api(`${P}/tools/${enc(name)}/demote`, { method: 'POST', body: { hash, to, ...reasonField(reason) } }),
  proposals: () => api(`${P}/proposals`),
  decide: (id, decision) => api(`${P}/proposals/${enc(id)}/decide`, { method: 'POST', body: { decision } }),
  importBundle: (bundleB64, { password, allowNewVersion = false, addVersionConfirm } = {}) =>
    api(`${P}/import`, { method: 'POST', body: { bundle_b64: bundleB64, ...(password ? { password } : {}), ...(allowNewVersion ? { allow_new_version: true, add_version_confirm: addVersionConfirm || '' } : {}) } }),
}

/** Download a signed bundle. The body is binary, so this does not go through api(). Never throws. */
export async function exportBundle(name, hash, { password } = {}) {
  try {
    const headers = await authHeaders()
    headers['Content-Type'] = 'application/json'
    const res = await fetch(`${httpBase()}${P}/tools/${enc(name)}/export`, { method: 'POST', headers, body: JSON.stringify({ hash, ...(password ? { password } : {}) }) })
    if (!res.ok) {
      let data = null
      try { data = await res.json() } catch { data = null }
      return { ok: false, status: res.status, data, missing: res.status === 404, error: null }
    }
    const blob = await res.blob()
    return { ok: true, status: res.status, blob, data: null, missing: false, error: null }
  } catch {
    return { ok: false, status: 0, data: null, missing: false, error: 'network' }
  }
}

export function saveBlob(name, blob) {
  try {
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = name
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    return true
  } catch {
    return false
  }
}
