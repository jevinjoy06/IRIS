// The renderer window exposes config (hub URL/token) and OAuth tokens through its preload bridge, so it
// must only ever show IRIS's own UI. Anything else (a link in model output, a redirect, window.open)
// is refused, and a real web link is handed to the OS browser instead.
const { pathToFileURL } = require('url')

function sameApp(url, { isDev, indexUrl }) {
  try {
    const u = new URL(url)
    if (isDev) return u.origin === 'http://localhost:5173'
    return indexUrl ? u.protocol === 'file:' && u.pathname === new URL(indexUrl).pathname : false
  } catch {
    return false
  }
}

function externalHttp(url) {
  try {
    const u = new URL(url)
    return (u.protocol === 'https:' || u.protocol === 'http:') && !u.username && !u.password
  } catch {
    return false
  }
}

// guard(webContents, { isDev, indexPath, openExternal })
function guardWindow(webContents, { isDev, indexPath, openExternal }) {
  const indexUrl = indexPath ? pathToFileURL(indexPath).href : null
  webContents.setWindowOpenHandler(({ url }) => {
    if (externalHttp(url)) openExternal(url)
    return { action: 'deny' }
  })
  webContents.on('will-navigate', (e, url) => {
    if (sameApp(url, { isDev, indexUrl })) return
    e.preventDefault()
    if (externalHttp(url)) openExternal(url)
  })
  webContents.on('will-redirect', (e, url) => {
    if (!sameApp(url, { isDev, indexUrl })) e.preventDefault()
  })
  webContents.on('will-attach-webview', (e) => e.preventDefault())
}

// IRIS's UI needs no camera, mic, geolocation, USB/HID etc. (voice runs in a separate Python process).
// Deny every renderer permission request and check so injected/remote content cannot ask.
function denyPermissions(session) {
  if (!session) return
  session.setPermissionRequestHandler((_wc, _permission, callback) => callback(false))
  session.setPermissionCheckHandler(() => false)
  if (typeof session.setDevicePermissionHandler === 'function') session.setDevicePermissionHandler(() => false)
}

module.exports = { guardWindow, sameApp, externalHttp, denyPermissions }
