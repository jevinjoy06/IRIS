const { app, BrowserWindow, globalShortcut, dialog, ipcMain, screen, safeStorage, Notification, shell: electronShell } = require('electron')
const { OAuthSession } = require('./oauth_core')
const { makeOAuthStore } = require('./lib/oauth_store')
const path = require('path')
const fs = require('fs')
const os = require('os')

const { resolvePaths } = require('./lib/paths')
const cfgLib = require('./lib/config')
const { fetchCompat } = require('./lib/compat')
const navguard = require('./lib/navguard')
const { isTrustedEvent, guardIpc } = require('./lib/ipcguard')
const { applyHubCsp } = require('./lib/csp')
const { validMode } = require('./lib/validate')
const { pathToFileURL } = require('url')
const { session } = require('electron')
const shell = require('./shell') // tray, deep links, updater, onboarding, hub control

const isDev = process.env.NODE_ENV === 'development'
const SMOKE = process.env.IRIS_SMOKE === '1' || process.argv.includes('--smoke')

// Everything the app persists (config.json, window-state.json) lives in %APPDATA%/IRIS,
// never in the install dir or the source tree.
app.setName('IRIS')
app.whenReady().then(() => {
  navguard.denyPermissions(session.defaultSession)
  // Second CSP (intersected with the page's own): connect-src limited to the configured hub origin.
  applyHubCsp(session.defaultSession, cfgLib.rendererConfig(appConfig, os.hostname(), cfgLib.profileFromArgv(process.argv, process.env)).hubUrl)
})
// SA-AUTH-07: an e2e run must be isolated from the real %APPDATA%\IRIS / %LOCALAPPDATA%\IRIS, or it does not start at all.
{
  const problem = require('./lib/e2eguard').assertIsolated()
  if (problem) {
    console.error(`[iris] refusing to start: ${problem}`)
    app.exit(3)
  }
}
const P = resolvePaths({
  isPackaged: app.isPackaged,
  resourcesPath: process.resourcesPath,
  appPath: app.getAppPath(),
})
if (process.argv.includes('--migrate-legacy-config')) P.allowLegacyMigration = true
app.setPath('userData', P.configDir)
// SA-AUTH-05 migration: no owner token in config.json (roaming); only an isolated e2e run may keep a test token there.
const KEEP_CONFIG_TOKEN = require('./lib/e2eguard').e2eOn(process.env) && process.env.IRIS_ALLOW_CONFIG_TOKEN === '1'
const scrubbed = cfgLib.scrubClearToken(P, { keep: KEEP_CONFIG_TOKEN })
let appConfig = cfgLib.loadConfig(P).config

const SIZES = {
  ambient: { width: 420, height: 720, minWidth: 360, minHeight: 540 },
  command: { width: 1180, height: 760, minWidth: 900, minHeight: 600 },
}
const ANIM_MS = 240

let win = null
// Every IPC channel of the main window goes through this: top frame of OUR page in OUR window only.
const mainIpc = guardIpc(ipcMain, (e) =>
  isTrustedEvent(e, {
    allowUrl: (u) => navguard.sameApp(u, { isDev, indexUrl: P.distIndex ? pathToFileURL(P.distIndex).href : null }),
    webContents: () => win && win.webContents,
  }))
let mode = 'ambient'
let animTimer = null

const statePath = () => path.join(app.getPath('userData'), 'window-state.json')

function loadState() {
  try {
    return JSON.parse(fs.readFileSync(statePath(), 'utf8'))
  } catch {
    return {}
  }
}

function saveState(patch) {
  try {
    fs.writeFileSync(statePath(), JSON.stringify({ ...loadState(), ...patch }))
  } catch (err) {
    console.warn('[iris] could not persist window state', err.message)
  }
}

// Ambient sits in the bottom-right of the work area like a presence widget;
// Command Center is centred. Both clamp to the display the window is on.
function targetBounds(nextMode) {
  const size = SIZES[nextMode]
  const cur = win ? win.getBounds() : { x: 0, y: 0, width: size.width, height: size.height }
  const { workArea } = screen.getDisplayMatching(cur)
  const width = Math.min(size.width, workArea.width)
  const height = Math.min(size.height, workArea.height)
  if (nextMode === 'ambient') {
    return { width, height, x: workArea.x + workArea.width - width - 24, y: workArea.y + workArea.height - height - 24 }
  }
  return {
    width,
    height,
    x: workArea.x + Math.round((workArea.width - width) / 2),
    y: workArea.y + Math.round((workArea.height - height) / 2),
  }
}

const easeOutExpo = (t) => (t >= 1 ? 1 : 1 - Math.pow(2, -10 * t))

function animateTo(to) {
  clearInterval(animTimer)
  const from = win.getBounds()
  const t0 = Date.now()
  animTimer = setInterval(() => {
    if (!win || win.isDestroyed()) return clearInterval(animTimer)
    const p = Math.min(1, (Date.now() - t0) / ANIM_MS)
    const e = easeOutExpo(p)
    win.setBounds({
      x: Math.round(from.x + (to.x - from.x) * e),
      y: Math.round(from.y + (to.y - from.y) * e),
      width: Math.round(from.width + (to.width - from.width) * e),
      height: Math.round(from.height + (to.height - from.height) * e),
    })
    if (p >= 1) clearInterval(animTimer)
  }, 16)
}

function applyMode(next, { animate = true } = {}) {
  if (!win || !validMode(next)) return
  mode = next
  const size = SIZES[next]
  win.setMinimumSize(Math.min(size.minWidth, 320), Math.min(size.minHeight, 320))
  const to = targetBounds(next)
  if (animate && win.isVisible()) animateTo(to)
  else win.setBounds(to)
  // Pinning only makes sense for the small widget.
  if (next === 'command') win.setAlwaysOnTop(false)
  else if (loadState().pinned) win.setAlwaysOnTop(true, 'floating')
  saveState({ mode: next })
}

function createWindow() {
  mode = loadState().mode === 'command' ? 'command' : 'ambient'
  const size = SIZES[mode]
  win = new BrowserWindow({
    width: size.width,
    height: size.height,
    minWidth: 320,
    minHeight: 320,
    backgroundColor: '#06070b',
    frame: false,
    show: false,
    title: 'IRIS Client',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      // Sandboxed: the preload only needs electron's ipcRenderer/contextBridge. Config and hostname
      // arrive from the main process over iris:get-config.
      sandbox: true,
      // No DevTools in the installed app: its console would hand a page script the preload bridge.
      devTools: isDev || !app.isPackaged,
    },
  })
  navguard.guardWindow(win.webContents, {
    isDev,
    indexPath: P.distIndex,
    openExternal: (u) => electronShell.openExternal(u),
  })
  win.setBounds(targetBounds(mode))
  if (mode === 'ambient' && loadState().pinned) win.setAlwaysOnTop(true, 'floating')
  // `--hidden` (start-at-login) keeps the window in the tray until the user opens it.
  const startHidden = process.argv.includes('--hidden') && shell.hasTray()
  win.once('ready-to-show', () => {
    if (!startHidden) win.show()
  })

  if (isDev) win.loadURL('http://localhost:5173')
  else win.loadFile(P.distIndex)

  win.on('closed', () => {
    clearInterval(animTimer)
    win = null
  })
}

// --- OAuth device pairing -----------------------------------------------------
// config.json {"auth": "oauth"} (and no hub_token) makes this app pair with the hub through the
// device-code flow. The refresh token lives only here in the main process, encrypted with the OS
// credential store (Electron safeStorage; DPAPI / Keychain / libsecret), never in the renderer.
let oauth = null
let lastPrompt = null

function initOAuth() {
  const cfg = appConfig
  if (cfg.hub_token) return
  // No token and the hub is THIS machine: the hub gives this app its own revocable grant with zero typing
  // (POST /api/oauth/local_grant, loopback only). Anything else must pair explicitly: auth "oauth" (device code or a
  // Pair a device code from the hub's Settings).
  const localOwner = cfg.auth !== 'oauth' && cfgLib.isLocalUrl(cfg.hub_url || 'ws://localhost:7865/ws')
  if (cfg.auth !== 'oauth' && !localOwner) return
  const keyDirs = [P.dataDir, path.join(P.hubBundle, 'hub')]
  const readTrim = (f) => {
    for (const dir of keyDirs) {
      try {
        const v = fs.readFileSync(path.join(dir, f), 'utf8').trim()
        if (v.length >= 32) return v
      } catch {
        /* not there / not ours */
      }
    }
    return null
  }
  oauth = new OAuthSession({
    localOwner,
    // least privilege (QA-LIVE-03): only the hub PC's own app asks for admin; a remote device ("Pair again") asks for client
    scope: localOwner ? 'client admin' : 'client',
    localHubKey: () => readTrim('hub_signing.pub'),
    localSecret: () => readTrim('local_owner.key'),
    hubUrl: cfg.hub_url || 'ws://localhost:7865/ws',
    deviceName: cfg.device_name || os.hostname(),
    store: makeOAuthStore({ dir: app.getPath('userData'), hubUrl: cfg.hub_url || '', safeStorage }),
    insecure: Boolean(cfg.allow_insecure_hub),
    onPrompt: (p) => {
      lastPrompt = p
      if (win && !win.isDestroyed()) win.webContents.send('iris:oauth-prompt', p)
    },
    openUrl: (u) => {
      if (/^https?:\/\//.test(u)) electronShell.openExternal(u)
    },
  })
}

// SA-AUTH-05: every credential this process hands out (to the page, quick capture, helpers) passes the plaintext rule for the hub
// it is about to be sent to, whatever the credential kind and however the address got into config.json.
function transportProblem() {
  const profile = cfgLib.profileFromArgv(process.argv, process.env)
  let url
  try {
    url = cfgLib.resolveProfile(appConfig, profile).hub_url || appConfig.hub_url || 'ws://localhost:7865/ws'
    require('./oauth_core').checkHubUrl(url, Boolean(appConfig.allow_insecure_hub))
    return null
  } catch (err) {
    return String(err.message || err)
  }
}

mainIpc.handle('iris:oauth-token', async () => {
  const blocked = transportProblem()
  if (blocked) return { token: null, error: blocked }
  if (!oauth) {
    // legacy shared-token mode (isolated dev profiles only; the app no longer writes this): the token lives only here
    return { token: cfgLib.rawHubToken(appConfig, cfgLib.profileFromArgv(process.argv, process.env)) || null }
  }
  try {
    return { token: await oauth.getAccessToken() }
  } catch (err) {
    return { token: null, error: String(err.message || err) }
  }
})
mainIpc.handle('iris:oauth-status', () => (oauth ? { enabled: true, ...oauth.status() } : { enabled: false }))
// R4-04a: "why can't I reach the hub?" The renderer passes only what it knows (connection state, close code, the hub's
// /status snapshot); the hub address, the pinned key and the credential kind come from here. Read-only checks.
mainIpc.handle('iris:netdiag', async (_e, c) => {
  const x = c && typeof c === 'object' ? c : {}
  const status = x.hubStatus && typeof x.hubStatus === 'object' ? x.hubStatus : {}
  let pinned = null
  try {
    pinned = (oauth && oauth.store.load() && oauth.store.load().hub_key) || null
  } catch {
    pinned = null
  }
  return require('./lib/netdiag').runDiagnosis({
    hubUrl: appConfig.hub_url || 'ws://localhost:7865/ws',
    pinnedKey: typeof pinned === 'string' ? pinned : null,
    oauthDevice: !appConfig.hub_token,
    connected: x.connected === true,
    closeCode: Number.isInteger(x.closeCode) ? x.closeCode : null,
    refreshError: typeof x.refreshError === 'string' ? x.refreshError.slice(0, 40) : null,
    force: x.force === true,
    hubStatus: { ollama: { status: String((status.ollama && status.ollama.status) || '').slice(0, 20) || undefined }, safe_mode: status.safe_mode && status.safe_mode.active ? { active: true, reason: String(status.safe_mode.reason || '').slice(0, 120) } : null },
  })
})
// "Open Tailscale" button: start the tray app from its fixed install path (no argument comes from the page).
mainIpc.handle('iris:open-tailscale', () => {
  const exe = path.join(process.env.ProgramFiles || 'C:\\Program Files', 'Tailscale', 'tailscale-ipn.exe')
  if (process.platform !== 'win32' || !fs.existsSync(exe)) return false
  require('child_process').spawn(exe, [], { detached: true, stdio: 'ignore', windowsHide: false }).unref()
  return true
})
// "Pair again": after a native confirmation, mark this device as not set up and restart so the pairing screens show.
// Credentials are not deleted here; the new pairing replaces them.
mainIpc.handle('iris:repair', async () => {
  const r = await dialog.showMessageBox(win && !win.isDestroyed() ? win : undefined, {
    type: 'question', buttons: ['Pair again', 'Cancel'], defaultId: 1, cancelId: 1, noLink: true,
    message: 'Pair this device again?', detail: 'IRIS restarts and shows the pairing screens. Nothing on your desktop changes.',
  })
  if (r.response !== 0) return false
  cfgLib.saveConfig(P, { onboarded: false })
  app.relaunch()
  app.exit(0)
  return true
})
mainIpc.handle('iris:oauth-prompt', () => lastPrompt)
mainIpc.handle('iris:oauth-invalidate', () => oauth?.invalidate())
mainIpc.handle('iris:oauth-logout', async () => {
  await oauth?.logout()
  return true
})

mainIpc.handle('iris:get-mode', () => mode)
mainIpc.on('iris:set-mode', (_e, next) => {
  if (validMode(next) && next !== mode) applyMode(next)
})
mainIpc.handle('iris:toggle-pin', () => {
  if (!win) return false
  const next = !loadState().pinned
  saveState({ pinned: next })
  if (mode === 'ambient') win.setAlwaysOnTop(next, 'floating')
  return next
})
mainIpc.on('iris:minimize', () => win?.minimize())
// With a tray icon (installed app) the close button hides the window; Quit is in the tray menu.
mainIpc.on('iris:close', () => (shell.hasTray() ? win?.hide() : win?.close()))

// Single instance: a second launch (or an iris:// link) focuses the running app.
const gotLock = SMOKE ? true : app.requestSingleInstanceLock()
if (!gotLock) {
  app.quit()
}

function showMain() {
  if (!win) return createWindow()
  if (win.isMinimized()) win.restore()
  win.show()
  win.focus()
}

// OS toast for an urgent proactive card while the window is in the background. The renderer decides
// WHEN (unfocused + warn/suggest/toast card); a click focuses the window and tells it which card.
mainIpc.on('iris:notify', (_e, p) => {
  if (!p || typeof p !== 'object' || !Notification.isSupported()) return
  const clip = (v, n) => String(v ?? '').replace(/[\x00-]+/g, ' ').slice(0, n)
  const n = new Notification({ title: clip(p.title, 80) || 'IRIS', body: clip(p.body, 200), silent: false })
  n.on('click', () => {
    showMain()
    win?.webContents.send('iris:notify-click', clip(p.id, 100))
  })
  n.show()
})

// R3-02a: OS toast for a pending confirmation, with Approve/Deny buttons only when the card is the single pending one
// and of an ordinary risk class (see lib/confirmToast). The renderer re-validates before honouring an approve.
const { buildToast, answerForAction } = require('./lib/confirmToast')
mainIpc.on('iris:confirm-toast', (_e, card) => {
  if (!card || typeof card !== 'object' || !Notification.isSupported()) return
  const toast = buildToast(card)
  const n = new Notification({ title: toast.title, body: toast.body, silent: false, actions: toast.actions })
  n.on('action', (_ev, index) => win?.webContents.send('iris:confirm-toast-answer', answerForAction(index, toast)))
  n.on('click', () => showMain())
  n.show()
})

// NF-09 alarms: a local copy of the hub's alarms that fires even if the hub is down or the window is hidden.
// The renderer forwards the hub's `alarm_sync` snapshots here; ringing brings the window forward, shows an OS
// notification and tells the renderer (AlarmCard) to loop the sound until the owner dismisses or snoozes.
const { createAlarmManager } = require('./lib/alarms')
const { powerSaveBlocker } = require('electron')
const alarmManager = createAlarmManager({
  file: path.join(P.configDir, 'alarms.json'),
  powerBlocker: powerSaveBlocker,
  onRing: (a) => {
    showMain()
    win?.webContents.send('iris:alarm-ring', a)
    if (Notification.isSupported()) new Notification({ title: 'IRIS alarm', body: String(a.label || 'Alarm').slice(0, 200), silent: false }).show()
  },
})
app.whenReady().then(() => alarmManager.load())
mainIpc.on('iris:alarms-sync', (_e, list) => alarmManager.sync(list))
mainIpc.handle('iris:alarm-action', (_e, p) => {
  if (!p || typeof p !== 'object') return { ok: false, error: 'bad request' }
  return p.action === 'snooze' ? alarmManager.snooze(Number(p.id), p.minutes) : alarmManager.dismiss(Number(p.id))
})

// R2-02 quick capture (Ctrl+Shift+Space): a tiny window that posts to the hub's /api/capture with this device's token.
const { createQuickCapture } = require('./lib/quickcapture')
function registerQuickCapture() {
  const qc = createQuickCapture({
    BrowserWindow, globalShortcut, screen,
    getHubUrl: () => appConfig.hub_url || 'ws://localhost:7865/ws',
    getToken: async () => {
      if (transportProblem()) return ''
      return appConfig.hub_token ? appConfig.hub_token : oauth ? oauth.getAccessToken() : ''
    },
    htmlPath: path.join(__dirname, 'capture.html'),
    preloadPath: path.join(__dirname, 'capture-preload.js'),
    log: (m) => console.warn('[iris]', m),
  })
  qc.register(ipcMain)
}

// Live view: allow-list guard, the narrow hls fetch, native host confirmation, and the live-active flag.
const { createLiveGuard } = require('./lib/liveGuard')
const liveHostsPath = () => path.join(app.getPath('userData'), 'live_hosts.json')
const liveGuard = createLiveGuard({
  catalog: require('./lib/live_catalog.json'),
  loadOwnerHosts: () => { try { return JSON.parse(fs.readFileSync(liveHostsPath(), 'utf8')) } catch { return [] } },
  saveOwnerHosts: (hosts) => fs.writeFileSync(liveHostsPath(), JSON.stringify(hosts)),
  confirmDialog: async (host, requester) => (await dialog.showMessageBox(win && !win.isDestroyed() ? win : undefined, {
    type: 'question', buttons: ['Allow', 'Cancel'], defaultId: 1, cancelId: 1, title: 'Allow live stream host',
    message: `Allow live streams from ${host}?`,
    detail: `Requested by: ${requester}

IRIS will play streams from this site inside its viewer. Only allow sites you trust; sites that point at your own network are always refused.`,
  })).response === 0,
  // Mirror "a live tile is on screen" to userData/live_active.json (with our pid) so the device-side screenshot
  // helper (a separate Python process) refuses too; a crashed app leaves a dead pid, which the helper ignores.
  onActiveChange: (on) => {
    const f = path.join(app.getPath('userData'), 'live_active.json')
    if (on) fs.writeFileSync(f, JSON.stringify({ pid: process.pid }))
    else fs.rmSync(f, { force: true })
  },
  log: (m) => console.warn('[iris]', m),
})
app.on('will-quit', () => { try { fs.rmSync(path.join(app.getPath('userData'), 'live_active.json'), { force: true }) } catch { /* best effort */ } })
app.whenReady().then(() => {
  const ses = session.defaultSession
  ses.webRequest.onBeforeRequest({ urls: ['https://*/*', 'http://*/*'] }, liveGuard.onBeforeRequest)
  ses.webRequest.onBeforeSendHeaders({ urls: ['https://www.youtube-nocookie.com/*'] }, liveGuard.onBeforeSendHeaders)
})
// Sender-validated (top frame of our page in our window), and the live-active claim belongs to that sender.
mainIpc.handle('iris:live-fetch', async (_e, url) => liveGuard.fetchProxy(url))
mainIpc.handle('iris:live-confirm-host', async (_e, host, requester) => liveGuard.confirmHost(host, requester))
mainIpc.on('iris:live-active', (e, on) => liveGuard.setActive(on === true, e.sender.id))
app.on('web-contents-created', (_e, wc) => {
  const gone = () => liveGuard.ownerGone(wc.id)
  wc.on('destroyed', gone)
  wc.on('render-process-gone', gone)
  wc.on('did-start-navigation', (_ev, _url, _inPlace, isMainFrame) => { if (isMainFrame) gone() })
})

// R2-07 Ctrl+Shift+L: one in-memory picture of the front window, private apps refused, a short border flash as the cue.
const { createLookHere } = require('./lib/lookhere')
function flashBorder() {
  const { workArea } = screen.getDisplayNearestPoint(screen.getCursorScreenPoint())
  const f = new BrowserWindow({
    ...workArea, transparent: true, frame: false, focusable: false, skipTaskbar: true, alwaysOnTop: true, show: false, hasShadow: false,
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, devTools: false },
  })
  f.setIgnoreMouseEvents(true)
  f.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  f.loadURL('data:text/html,<body style="margin:0;height:100vh;box-sizing:border-box;border:6px solid %237fb4ff;border-radius:6px">')
  f.once('ready-to-show', () => f.showInactive())
  setTimeout(() => { if (!f.isDestroyed()) f.close() }, 450)
}
function registerLookHere() {
  const { desktopCapturer } = require('electron')
  createLookHere({
    globalShortcut, desktopCapturer, flash: flashBorder,
    getOwnIds: () => (win && !win.isDestroyed() ? [win.getMediaSourceId()] : []),
    liveActive: () => liveGuard.isActive(),
    onEvent: (ev) => { if (win && !win.isDestroyed()) win.webContents.send('iris:look', ev) },
    log: (m) => console.warn('[iris]', m),
  }).register()
}

// R2-13 About page: update status/check. Off until installers are signed (package.json iris.updatesEnabled).
const { createUpdates, whyOff } = require('./lib/updates')
const updatesFlag = (() => { try { return require(path.join(app.getAppPath(), 'package.json')).iris?.updatesEnabled === true } catch { return false } })()
const updatesParts = { flag: updatesFlag, packaged: app.isPackaged, autoUpdate: appConfig.auto_update, envOff: process.env.IRIS_NO_UPDATE === '1' }
const updates = createUpdates({
  enabled: !whyOff(updatesParts),
  reason: whyOff(updatesParts),
  loadUpdater: () => require('electron-updater').autoUpdater,
  log: (m) => console.warn('[iris]', m),
})
mainIpc.handle('iris:updates-status', () => updates.status())
mainIpc.handle('iris:updates-check', () => updates.check())

mainIpc.on('iris:get-config', (e) => {
  e.returnValue = cfgLib.rendererConfig(oauth && !appConfig.hub_token ? { ...appConfig, auth: 'oauth' } : appConfig, os.hostname(), cfgLib.profileFromArgv(process.argv, process.env))
})
mainIpc.handle('iris:app-info', () => ({
  version: app.getVersion(),
  packaged: app.isPackaged,
  role: appConfig.role,
  configFile: P.configFile,
  dataDir: P.dataDir,
}))
mainIpc.handle('iris:compat', () => fetchCompat(app.getVersion(), appConfig.hub_url))

app.on('second-instance', (_e, argv) => {
  shell.handleDeepLink(argv.find((a) => a.startsWith('iris://')), { showMain })
  showMain()
})
app.on('open-url', (e, url) => {
  e.preventDefault()
  shell.handleDeepLink(url, { showMain })
})

async function checkCompat() {
  const c = await fetchCompat(app.getVersion(), appConfig.hub_url)
  if (win && !win.isDestroyed()) win.webContents.send('iris:compat', c)
  if (c.level === 'warn' || c.level === 'error') shell.notify('IRIS version check', c.message)
  return c
}

async function runSmoke() {
  // Headless-ish self test used by scripts/package_smoke.mjs: load the real UI hidden, report, exit.
  const out = process.env.IRIS_SMOKE_OUT
  const result = { ok: false, version: app.getVersion(), packaged: app.isPackaged, mode: P.mode, configDir: P.configDir }
  try {
    win = new BrowserWindow({
      show: false,
      webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true },
    })
    await win.loadFile(P.distIndex)
    result.title = win.getTitle()
    result.rendererConfig = await win.webContents.executeJavaScript('window.irisConfig && {hubUrl: window.irisConfig.hubUrl, role: window.irisConfig.role}')
    result.hasBridge = await win.webContents.executeJavaScript('typeof window.irisWindow === "object" && typeof window.irisApp === "object"')
    result.compat = await fetchCompat(app.getVersion(), appConfig.hub_url)
    result.ok = Boolean(result.hasBridge)
  } catch (err) {
    result.error = String(err && err.message ? err.message : err)
  }
  if (out) fs.writeFileSync(out, JSON.stringify(result, null, 2))
  app.exit(result.ok ? 0 : 1)
}

if (gotLock) app.whenReady().then(async () => {
  if (SMOKE) return runSmoke()
  if (scrubbed.scrubbed) {
    // one-time notice (the token is already gone, so this can only appear once)
    dialog.showMessageBox({ type: 'info', buttons: ['OK'], noLink: true, message: 'IRIS removed a saved password from its settings file',
      detail: scrubbed.keptPairing
        ? 'An old copy of the hub shared owner token was still saved in clear text on this device. It has been deleted. This device stays paired with the hub: you do not need to do anything.'
        : scrubbed.needsPairing
        ? 'This device used to keep the hub\'s shared owner token in clear text. It has been deleted. Pair this device with a code from the hub\'s Settings > Pair a device.'
        : 'This PC used to keep the hub\'s shared owner token in clear text. It has been deleted; this app now signs in to the hub on this PC without it.' }).catch(() => {})
  }
  shell.registerProtocol(app)
  appConfig = await shell.ensureOnboarded({ app, P, cfgLib, appConfig })
  // First run only: the pairing screens just saved a new hub_url, but the narrowing CSP was built from the config at process start
  // (the default localhost hub). Re-apply it so the renderer may reach the hub it was just paired with, without a restart.
  applyHubCsp(session.defaultSession, cfgLib.rendererConfig(appConfig, os.hostname(), cfgLib.profileFromArgv(process.argv, process.env)).hubUrl)
  initOAuth()
  createWindow()
  shell.init({ app, P, cfgLib, getConfig: () => appConfig, setConfig: (c) => (appConfig = c), showMain, getWin: () => win, checkCompat })
  setTimeout(checkCompat, 3000)
  // Global Ctrl+Space: summon the window and flip mode. Falls back silently
  // (the renderer also handles Ctrl+Space while focused) if the OS or an IME owns it.
  const ok = globalShortcut.register('Control+Space', () => {
    if (!win) return
    if (win.isMinimized()) win.restore()
    win.show()
    win.focus()
    win.webContents.send('iris:toggle-mode')
  })
  if (!ok) console.warn('[iris] Ctrl+Space is taken by another app; using in-window hotkey only')
  // R3-02b presence key: the renderer forwards one `presence_approve` frame; the hub decides.
  const pk = require('./lib/presenceKey').registerPresenceKey({
    globalShortcut, chord: appConfig.presence_chord, send: () => win && win.webContents.send('iris:presence-key'),
  })
  if (!pk.ok && pk.reason !== 'disabled') console.warn(`[iris] presence key ${pk.chord} unavailable: ${pk.reason}`)
  registerQuickCapture()
  registerLookHere()
})

app.on('will-quit', () => { globalShortcut.unregisterAll(); shell.stopHelpers() })

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin' && !shell.hasTray()) app.quit()
})

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow()
})
