// Credential acquisition for the client.
//
// Contract:
//   ensureCredential({ config, pairFile?, pasted?, oauth? }) -> Promise<{ token, source, hub_url?, oauth? }>
//   Rejects with Error(code = 'NEEDS_CREDENTIAL') when none can be obtained.
//
// Order: a pasted token, config.hub_token, an iris-pair.json pairing file (legacy shared token,
// written by scripts/pair.py), and finally the OAuth device flow when `oauth` is given:
//   oauth = { hubUrl, deviceName, store, onPrompt({userCode, verificationUri, ...}), openUrl, fetchImpl?, code? }
// The device flow shows the code through onPrompt, polls until the owner approves, stores only the
// refresh token (store = OS credential store) and returns a short-lived access token with oauth: true.
// A credential already stored for this hub is reused without prompting.
const fs = require('fs')
const { OAuthSession } = require('../oauth_core')

function readPairFile(file, now = Date.now()) {
  const data = JSON.parse(fs.readFileSync(file, 'utf8'))
  if (!data || typeof data.token !== 'string' || data.token.length < 8) throw new Error('That pairing file is incomplete: make a new one on the PC that runs IRIS.')
  if (data.expires_at && Date.parse(data.expires_at) < now) throw new Error('That pairing file has expired: make a new one on the PC that runs IRIS.')
  return data
}

async function ensureCredential({ config = {}, pairFile, pasted, oauth } = {}) {
  if (pasted && pasted.trim()) return { token: pasted.trim(), source: 'pasted' }
  if (config.hub_token) return { token: config.hub_token, source: 'config' }
  if (pairFile) {
    const d = readPairFile(pairFile)
    return { token: d.token, source: 'pairfile', hub_url: d.hub_url }
  }
  if (oauth) {
    const { code, expectKey, previousKey, confirmedChange, also, ...opts } = oauth
    const session = new OAuthSession({ ...opts })
    // code: the one-time code from the hub's Settings -> Pair a device; no approval step, nothing to wait for
    const token = code ? await session.pairWithCode(code, { expectKey, previousKey, confirmedChange, also }) : await session.getAccessToken() // device flow may block until the owner approves
    return { token, source: 'oauth', oauth: true, session }
  }
  const err = new Error('This device is not connected yet: type the pairing code from your PC, or pick a pairing file.')
  err.code = 'NEEDS_CREDENTIAL'
  throw err
}

module.exports = { ensureCredential, readPairFile }
