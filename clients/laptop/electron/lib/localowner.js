// The app on the hub PC signs in as the hub's own local app: it proves it can read the owner-only key files in the
// hub's data folder (OAuthSession sends that proof only over loopback, and only to the hub whose public key sits next
// to it). Shared by the main window and first-run setup. The hub's token is never read or copied.
const fs = require('fs')
const path = require('path')

// -> { localHubKey, localSecret }: readers for OAuthSession. P: lib/paths.resolvePaths().
function localKeys(P) {
  const dirs = [P.dataDir, path.join(P.hubBundle, 'hub')]
  const read = (name) => {
    for (const dir of dirs) {
      try {
        const value = fs.readFileSync(path.join(dir, name), 'utf8').trim()
        if (value.length >= 32) return value
      } catch {
        /* not there / not ours */
      }
    }
    return null
  }
  return { localHubKey: () => read('hub_signing.pub'), localSecret: () => read('local_owner.key') }
}

module.exports = { localKeys }
