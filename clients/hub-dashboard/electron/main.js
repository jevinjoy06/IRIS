const { app, BrowserWindow, session, ipcMain, safeStorage } = require('electron')
const path = require('path')
const { pathToFileURL } = require('url')
const fs = require('fs')
const os = require('os')
const { createHubAuth } = require('./auth')

const isDev = process.env.NODE_ENV === 'development'

function createWindow() {
  const win = new BrowserWindow({
    width: 1180,
    height: 760,
    minWidth: 820,
    minHeight: 560,
    backgroundColor: '#07070d',
    titleBarStyle: process.platform === 'darwin' ? 'hiddenInset' : 'default',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false, // preload reads config.json; contextIsolation stays on
      devTools: isDev || !app.isPackaged,
    },
  })

  // Only ever show the dashboard's own UI: no popups, no navigation away, no web permissions.
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  // SEC-R5-02: this window's preload hands the hub token to the page, so it may only ever show OUR bundle
  // (the exact dist/index.html, or the dev server origin), never an arbitrary file: URL.
  const indexUrl = pathToFileURL(path.join(__dirname, '../dist/index.html')).href
  win.webContents.on('will-navigate', (e, url) => {
    let ok = false
    try {
      const u = new URL(url)
      ok = (isDev && u.origin === 'http://localhost:5174') || (u.protocol === 'file:' && u.href.split(/[?#]/)[0] === indexUrl)
    } catch {
      ok = false
    }
    if (!ok) e.preventDefault()
  })
  win.webContents.on('will-redirect', (e) => e.preventDefault())
  win.webContents.on('will-attach-webview', (e) => e.preventDefault())

  if (isDev) {
    win.loadURL('http://localhost:5174')
  } else {
    win.loadFile(path.join(__dirname, '../dist/index.html'))
  }
}

// Credential for the hub: see electron/auth.js. The IRIS Client's OAuth core + store are reused (same repo).
function loadConfig() {
  try {
    return JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'config.json'), 'utf8'))
  } catch {
    return {}
  }
}
let hubAuth = null
function initAuth() {
  const cfg = loadConfig()
  const laptop = path.join(__dirname, '..', '..', 'laptop', 'electron')
  const oauthCore = require(path.join(laptop, 'oauth_core.js'))
  const { makeOAuthStore } = require(path.join(laptop, 'lib', 'oauth_store.js'))
  const dataDir = process.env.IRIS_HOME || (process.platform === 'win32'
    ? path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'), 'IRIS')
    : path.join(process.env.XDG_DATA_HOME || path.join(os.homedir(), '.local', 'share'), 'iris'))
  hubAuth = createHubAuth({
    cfg,
    oauthCore,
    store: makeOAuthStore({ dir: app.getPath('userData'), hubUrl: cfg.hub_ws || '', safeStorage }),
    keyDirs: [dataDir, path.join(__dirname, '..', '..', '..', 'hub')],
    deviceName: `IRIS Control Center (${os.hostname()})`,
  })
}

// Only this app's own page, top frame, may ask for a token.
function trustedSender(e) {
  const f = e.senderFrame
  return Boolean(f && f === e.sender.mainFrame && (f.url.startsWith('file:') || (isDev && f.url.startsWith('http://localhost:5174'))))
}
ipcMain.handle('iris-dash:token', async (e) => {
  if (!trustedSender(e)) throw new Error('untrusted sender')
  return hubAuth ? hubAuth.getToken() : { token: null, error: 'auth not initialised' }
})
ipcMain.handle('iris-dash:invalidate', (e) => {
  if (!trustedSender(e)) throw new Error('untrusted sender')
  hubAuth?.invalidate?.()
})

app.whenReady().then(() => {
  try {
    initAuth()
  } catch (err) {
    console.error('[iris-dash] auth init failed:', err)
  }
  session.defaultSession.setPermissionRequestHandler((_wc, _p, cb) => cb(false))
  session.defaultSession.setPermissionCheckHandler(() => false)
  createWindow()
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow()
})
