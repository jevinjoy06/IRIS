import { config } from './config'

// Credentials for the hub. Two modes:
//  - legacy: config.hubToken (hub_token in config.json), sent as-is
//  - oauth:  the Electron main process owns the refresh token and hands out short-lived
//            access tokens (window.irisAuth.getToken); this file never sees the refresh token.
// In Electron BOTH modes (paired OAuth and the legacy shared token) fetch the credential from the main process
// on demand; irisConfig never carries it. Plain-browser dev has no irisAuth and uses ?token=.
export const oauthEnabled = () => (config.auth === 'oauth' || config.auth === 'token') && typeof window !== 'undefined' && Boolean(window.irisAuth)

let lastError = null
export const authError = () => lastError

// Resolves to the token to present now ('' when none). Blocks while this device is being
// paired (the user must approve the code), which is why the WebSocket is opened only after it.
export async function currentToken() {
  if (!oauthEnabled()) return config.hubToken
  try {
    const r = await window.irisAuth.getToken()
    lastError = r?.error || null
    return r?.token || ''
  } catch (err) {
    lastError = err?.message || 'token request failed'
    return ''
  }
}

export function invalidateToken() {
  if (oauthEnabled()) window.irisAuth.invalidate().catch(() => {})
}

export async function authHeaders() {
  const token = await currentToken()
  return token ? { Authorization: `Bearer ${token}` } : {}
}

// This device's hub-identity proof key and id (OAuth only; null for a legacy shared-token install).
export async function currentProof() {
  if (!oauthEnabled()) return null
  try {
    const st = await window.irisAuth.status()
    return st?.proofKey && st?.grantId ? { key: st.proofKey, keyId: st.grantId } : null
  } catch {
    return null
  }
}
