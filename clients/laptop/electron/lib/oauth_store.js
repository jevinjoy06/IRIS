// Refresh-token storage for the OAuth device flow, shared by main.js and the onboarding wizard.
// Encrypted with the OS credential store (Electron safeStorage: DPAPI / Keychain / libsecret);
// falls back to a 0600 file only when the OS offers no encryption.
const fs = require('fs')
const path = require('path')

function makeOAuthStore({ dir, hubUrl, safeStorage }) {
  let host = 'hub'
  try {
    host = new URL(hubUrl).host.replace(/[^A-Za-z0-9.-]/g, '_')
  } catch {
    /* default name */
  }
  const file = path.join(dir, `oauth-${host}.bin`)
  return {
    load() {
      try {
        const raw = fs.readFileSync(file)
        if (raw[0] === 0x7b) return JSON.parse(raw.toString('utf8')) // plaintext fallback file
        return JSON.parse(safeStorage.decryptString(raw))
      } catch {
        return null
      }
    },
    save(data) {
      const json = JSON.stringify(data)
      let payload = Buffer.from(json, 'utf8')
      if (safeStorage.isEncryptionAvailable()) payload = safeStorage.encryptString(json)
      else console.warn('[iris] OS credential store unavailable; saving the refresh token in a 0600 file')
      fs.mkdirSync(dir, { recursive: true })
      const tmp = `${file}.tmp`
      fs.writeFileSync(tmp, payload, { mode: 0o600 })
      fs.renameSync(tmp, file)
    },
    clear() {
      try {
        fs.unlinkSync(file)
      } catch {
        /* nothing saved */
      }
    },
  }
}

module.exports = { makeOAuthStore }
