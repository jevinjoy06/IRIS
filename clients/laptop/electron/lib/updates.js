// R2-13 U2: thin status/check wrapper around electron-updater for the About page. Stays OFF until installers are signed:
// the switch is the same one shell.js uses (package.json iris.updatesEnabled, a packaged app, config auto_update, and no
// IRIS_NO_UPDATE). While off, status() says why in words and check() never touches the network.
function createUpdates({ enabled, reason = '', loadUpdater, log = () => {} }) {
  let state = enabled ? 'idle' : 'disabled'
  let version = ''
  let hooked = null

  function hook() {
    if (hooked) return hooked
    hooked = loadUpdater()
    hooked.on?.('checking-for-update', () => { state = 'checking' })
    hooked.on?.('update-available', (i) => { state = 'available'; version = String(i?.version || '') })
    hooked.on?.('update-not-available', () => { state = 'idle' })
    hooked.on?.('update-downloaded', (i) => { state = 'downloaded'; version = String(i?.version || version) })
    hooked.on?.('error', () => { state = 'error' })
    return hooked
  }

  return {
    status: () => (enabled ? { state, version } : { state: 'disabled', reason }),
    async check() {
      if (!enabled) return { state: 'disabled', reason }
      try {
        state = 'checking'
        await hook().checkForUpdates()
      } catch (e) {
        state = 'error'
        log(`update check failed: ${e?.message || e}`)
      }
      return { state, version }
    },
  }
}

// Why updates are off, in one sentence (the About page shows it).
function whyOff({ flag, packaged, autoUpdate, envOff }) {
  if (!flag) return 'they stay off until the installer is code-signed'
  if (!packaged) return 'this is a development build'
  if (autoUpdate === false) return 'auto_update is false in config.json'
  if (envOff) return 'IRIS_NO_UPDATE is set'
  return ''
}

module.exports = { createUpdates, whyOff }
