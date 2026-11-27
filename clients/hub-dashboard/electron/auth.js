// Hub credential for the dashboard, resolved in the Electron main process (the renderer only ever gets a short-lived
// access token over IPC, never a refresh token or a key file).
//
//   1. config.json hub_token set            -> legacy shared token (unchanged behaviour)
//   2. no token, hub_ws is loopback          -> the hub's own local-owner grant (POST /api/oauth/local_grant): the same
//      flow the IRIS Client uses on the hub machine, via the shared electron/oauth_core.js. The hub verifies the loopback
//      peer + the owner-only local_owner.key, which only this OS user can read. No copying a token by hand.
//   3. otherwise                             -> no credential; the UI says so (pair via the laptop client or set hub_token)
'use strict'
const fs = require('fs')
const path = require('path')

const LOOPBACK = new Set(['localhost', '127.0.0.1', '::1', '[::1]'])

function isLocalUrl(u) {
  try {
    return LOOPBACK.has(new URL(u).hostname)
  } catch {
    return false
  }
}

// Which credential mode applies. Pure.
function authMode(cfg) {
  if (cfg && cfg.hub_token) return 'token'
  if (cfg && cfg.auth !== 'none' && isLocalUrl((cfg && cfg.hub_ws) || 'ws://localhost:7865/ws')) return 'local'
  return 'none'
}

// Owner-only key files live in the hub's data dir (IRIS_HOME or the per-user default) or, in a source checkout, hub/.
function makeKeyReader(dirs) {
  return (file) => {
    for (const dir of dirs) {
      try {
        const v = fs.readFileSync(path.join(dir, file), 'utf8').trim()
        if (v.length >= 32) return v
      } catch {
        /* not there / not ours */
      }
    }
    return null
  }
}

// deps: { cfg, oauthCore, store, keyDirs, deviceName, fetchImpl? }
function createHubAuth({ cfg, oauthCore, store, keyDirs, deviceName, fetchImpl }) {
  const mode = authMode(cfg)
  if (mode === 'token') return { mode, getToken: async () => ({ token: cfg.hub_token }) }
  if (mode === 'none') {
    return { mode, getToken: async () => ({ token: null, error: 'no hub_token in config.json and the hub is not on this machine; pair this app or set hub_token' }) }
  }
  const read = makeKeyReader(keyDirs)
  const session = new oauthCore.OAuthSession({
    hubUrl: cfg.hub_ws || 'ws://localhost:7865/ws',
    deviceName,
    store,
    localOwner: true,
    localSecret: () => read('local_owner.key'),
    localHubKey: () => read('hub_signing.pub'),
    scope: 'client admin',
    clientId: 'iris-hub-dashboard',
    ...(fetchImpl ? { fetchImpl } : {}),
  })
  return {
    mode,
    session,
    async getToken() {
      try {
        return { token: await session.getAccessToken() }
      } catch (err) {
        return { token: null, error: String((err && err.message) || err), code: (err && err.code) || null }
      }
    },
    invalidate: () => session.invalidate(),
  }
}

module.exports = { authMode, isLocalUrl, makeKeyReader, createHubAuth }
