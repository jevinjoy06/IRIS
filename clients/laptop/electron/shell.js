// App shell around the window: tray, iris:// deep links, auto-update, start-at-login,
// first-run onboarding and hub control. Kept out of main.js so the window logic stays small.
const path = require('path')
const fs = require('fs')
const { isTrustedEvent, guardIpc } = require('./lib/ipcguard')
const { validModelName } = require('./lib/validate')
const { Tray, Menu, nativeImage, Notification, BrowserWindow, ipcMain, dialog, safeStorage, shell: electronShell } = require('electron')
const os = require('os')
const { ensureRuntime, runtimeStatus } = require('./lib/runtime')
const { hub, runHubctl, pickPython } = require('./lib/hubctl')
const { ensureCredential } = require('./lib/auth')
const { createCompanions } = require('./lib/companions')
const { helperSpecs, startHelpers, WANT_HELPERS } = require('./lib/helpers')
const { OAuthSession, parsePairInput, normalizeHubUrl, hubFingerprint, hostIsPrivatePath, urlHost, REPIN_PHRASE } = require('./oauth_core')
const { pairingWords } = require('./lib/safety_words')
const { localKeys } = require('./lib/localowner')
const { makeOAuthStore } = require('./lib/oauth_store')
const { fetchCompat } = require('./lib/compat')
const { parseDeepLink } = require('./lib/deeplink')
const navguard = require('./lib/navguard')

let tray = null
let companions = null // this PC's helpers (device agent, voice), supervised by the app
const helperStates = () => (companions ? companions.states() : {})
const EXTERNAL_ALLOW = new Set(['https://ollama.com/download', 'https://tailscale.com/download'])

const hasTray = () => tray !== null

function notify(title, body) {
  try {
    if (Notification.isSupported()) new Notification({ title, body }).show()
  } catch (err) {
    console.warn('[iris] notification failed:', err.message)
  }
}

// ---------------------------------------------------------------- deep links
// iris://open | command | ambient (see lib/deeplink.js)
function registerProtocol(app) {
  try {
    if (process.defaultApp && process.argv.length >= 2) {
      app.setAsDefaultProtocolClient('iris', process.execPath, [path.resolve(process.argv[1])])
    } else {
      app.setAsDefaultProtocolClient('iris')
    }
  } catch (err) {
    console.warn('[iris] could not register iris:// handler:', err.message)
  }
}

function handleDeepLink(url, { showMain }) {
  if (url && parseDeepLink(url)) showMain()
}

// ---------------------------------------------------------------- icons
function iconPath(P) {
  const candidates = [
    path.join(process.resourcesPath || '', 'icon.png'),
    path.join(__dirname, '..', 'build', 'icon.png'),
  ]
  return candidates.find((c) => fs.existsSync(c)) || null
}

// ---------------------------------------------------------------- auto-update
function updatesEnabled(app, config) {
  let flag = false
  try {
    flag = require(path.join(app.getAppPath(), 'package.json')).iris?.updatesEnabled === true
  } catch {
    /* no package.json flag */
  }
  return flag && app.isPackaged && config.auto_update !== false && process.env.IRIS_NO_UPDATE !== '1'
}

function initUpdater(app, config) {
  if (!updatesEnabled(app, config)) return null
  try {
    const { autoUpdater } = require('electron-updater')
    autoUpdater.autoDownload = true
    autoUpdater.on('error', (e) => console.warn('[iris] update check failed:', e && e.message))
    autoUpdater.on('update-downloaded', (info) => notify('IRIS update ready', `Version ${info.version} installs when you quit IRIS.`))
    autoUpdater.checkForUpdates().catch((e) => console.warn('[iris] update check failed:', e.message))
    return autoUpdater
  } catch (err) {
    console.warn('[iris] auto-update unavailable:', err.message)
    return null
  }
}

// ---------------------------------------------------------------- start at login
function setStartAtLogin(app, on) {
  if (!app.isPackaged) return false // never register the dev electron.exe
  app.setLoginItemSettings({ openAtLogin: Boolean(on), args: ['--hidden'] })
  return Boolean(on)
}

// ---------------------------------------------------------------- tray
function init(ctx) {
  const { app, P, cfgLib, getConfig, setConfig, showMain, getWin, checkCompat } = ctx
  initUpdater(app, getConfig())
  const icon = iconPath(P)
  if (!icon) return
  tray = new Tray(nativeImage.createFromPath(icon).resize({ width: 16, height: 16 }))
  const ctl = hub(P)
  let hubState = { running: false }

  const rebuild = () => {
    const cfg = getConfig()
    const items = [{ label: `IRIS ${app.getVersion()}`, enabled: false }, { label: 'Show IRIS', click: showMain }]
    if (cfg.role === 'hub') {
      items.push(
        { type: 'separator' },
        { label: `Hub: ${hubState.running ? (hubState.healthy ? 'running' : 'starting') : 'stopped'}`, enabled: false },
        { label: 'Start hub', enabled: !hubState.running, click: () => act(ctl.start) },
        { label: 'Stop hub', enabled: hubState.running, click: () => act(ctl.stop) },
        { label: 'Restart hub', click: () => act(ctl.restart) },
        { label: 'Open hub logs', click: () => electronShell.openPath(P.logDir) },
      )
    }
    items.push(
      { type: 'separator' },
      {
        label: 'Start IRIS at login',
        type: 'checkbox',
        checked: app.getLoginItemSettings().openAtLogin,
        enabled: app.isPackaged,
        click: (m) => {
          setStartAtLogin(app, m.checked)
          setConfig(cfgLib.saveConfig(P, { start_at_login: m.checked }))
        },
      },
      { label: 'Check hub version', click: async () => notify('IRIS', (await checkCompat()).message) },
      { type: 'separator' },
      { label: 'Quit IRIS', click: () => { tray = null; app.quit() } },
    )
    tray.setContextMenu(Menu.buildFromTemplate(items))
    tray.setToolTip(cfg.role === 'hub' ? `IRIS (hub ${hubState.running ? 'running' : 'stopped'})` : 'IRIS')
  }

  async function refresh() {
    if (getConfig().role === 'hub' && pickPython(P)) {
      try {
        hubState = await ctl.status()
      } catch (err) {
        hubState = { running: false, error: err.message }
      }
    }
    rebuild()
  }
  async function act(fn) {
    try {
      const r = await fn()
      if (r && r.message) notify('IRIS hub', r.message)
    } catch (err) {
      notify('IRIS hub error', err.message)
    }
    refresh()
  }

  tray.on('click', showMain)
  rebuild()
  refresh()
  setInterval(refresh, 15000).unref()
  // Hub PCs: bring the hub up with the app (Task Scheduler autostart covers logon without the app).
  if (getConfig().role === 'hub' && pickPython(P)) act(ctl.start)
  void getWin
}

// ---------------------------------------------------------------- onboarding
function ensureOnboarded({ app, P, cfgLib, appConfig }) {
  if (appConfig.onboarded) return Promise.resolve(appConfig)
  return new Promise((resolve) => {
    let done = false
    const win = new BrowserWindow({
      width: 640,
      height: 720,
      resizable: false,
      title: 'Welcome to IRIS',
      backgroundColor: '#07080c',
      autoHideMenuBar: true,
      webPreferences: { preload: path.join(__dirname, 'onboarding-preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true },
    })
    navguard.guardWindow(win.webContents, { isDev: false, indexPath: path.join(__dirname, 'onboarding.html'), openExternal: () => {} })
    const onboardUrl = require('url').pathToFileURL(path.join(__dirname, 'onboarding.html')).href
    const ob = guardIpc(ipcMain, (e) => isTrustedEvent(e, { allowUrl: (u) => u === onboardUrl, webContents: () => (win.isDestroyed() ? null : win.webContents) }))
    const progress = (p) => win.isDestroyed() || win.webContents.send('onboard:progress', p)
    let config = appConfig
    let session = null // OAuth session after pairing, for the wizard's setup calls

    ob.handle('onboard:state', () => ({
      version: app.getVersion(),
      configFile: P.configFile,
      dataDir: P.dataDir,
      runtime: runtimeStatus(P.runtimeDir, P.requirementsLock),
    }))

    ob.handle('onboard:remote', async (_e, { hubUrl, token, pairFile, code, insecure, confirmedWords, confirmedLink, repin }) => {
      let url = hubUrl
      let cred
      let pairCode = null
      let pin = null // the hub's PUBLIC KEY: from the QR (k=) or confirmed by the owner against the six per-pairing words
      // SA-AUTH-05: the pasted owner token / pairing file path is retired. It sent the OWNER credential (admin, every scope)
      // to whatever address was typed with no identity check, then kept it in clear in config.json. Pair with a code.
      if ((token && String(token).trim()) || pairFile) {
        return { ok: false, error: 'Pasting a shared key or a pairing file is no longer supported (it would give this device full control and is never checked against the hub). Open Settings > Pair a device on the PC that runs IRIS and type the code here.' }
      }
      if (!code || !String(code).trim()) return { ok: false, error: 'Type the pairing code shown in the hub\'s Pair a device window.' }
      if (code && String(code).trim()) {
        // a typed code, or the QR payload (hub address + code + hub id) pasted whole
        try {
          const parsed = parsePairInput(String(code), { insecure: Boolean(insecure) })
          pairCode = parsed.code
          pin = parsed.key
          url = parsed.hubUrl || url
          if (!pairCode) return { ok: false, error: 'That does not look like a pairing code (8 letters, like BCDF-GHJK).' }
          url = cfgLib.normalizeHubUrl(normalizeHubUrl(url, Boolean(insecure)))
          const fromLink = /^iris:\/\//i.test(String(code).trim())
          if (pin && fromLink) {
            // SA-AUTH-10: a pasted link/QR text CHOSE this hub and pins its key, which skips every comparison. Only the owner's own
            // machine or tailnet may be named that way, and the owner must see which hub (name, address, key) before the code is spent.
            if (!hostIsPrivatePath(urlHost(url).host)) return { ok: false, error: 'This link points at a hub outside this PC and your Tailscale network, so it was refused. Type the hub address yourself and compare the six words instead.' }
            const seenLink = await new OAuthSession({ hubUrl: url, insecure: Boolean(insecure) }).verifiedIdentity()
            if (seenLink.pubkey !== pin) return { ok: false, error: 'This is not the hub the link came from (hub key mismatch); no code was sent.' }
            if (confirmedLink !== hubFingerprint(seenLink.pubkey)) {
              return { ok: false, needsLinkConfirm: true, host: urlHost(url).host, name: seenLink.displayName || '', fingerprint: hubFingerprint(seenLink.pubkey), error: `This link wants to pair this PC with ${seenLink.displayName ? `"${seenLink.displayName}" at ` : 'the hub at '}${urlHost(url).host} (key ${hubFingerprint(seenLink.pubkey)}).` }
            }
          }
          if (!pin) {
            // typed address: the owner compares the SIX per-pairing words (made from the hub key AND this code, so a hub that ground a
            // keypair for the public fingerprint cannot know them) BEFORE the code is spent. Never the 48-bit public fingerprint.
            const seen = (await new OAuthSession({ hubUrl: url, insecure: Boolean(insecure) }).verifiedIdentity()).pubkey // throws if unreachable / unsigned / bad signature
            const words = pairingWords(seen, pairCode)
            if (!words) return { ok: false, error: 'That does not look like a pairing code (8 letters, like BCDF-GHJK).' }
            if (!Array.isArray(confirmedWords) || confirmedWords.join(' ') !== words.join(' ')) {
              return { ok: false, needsConfirm: true, words, fingerprint: hubFingerprint(seen), error: `Does the hub's Pair a device window show these six words?  ${words.join(' · ')}` }
            }
            pin = seen
          }
        } catch (err) {
          return { ok: false, error: err.message }
        }
      }
      try {
        if (pairFile && pairFile !== pickedPair) return { ok: false, error: 'Choose the pairing file with the file picker.' }
        {
          // Pair with a code (OAuth). The refresh token goes to the OS credential store; config.json keeps no secret.
          url = cfgLib.normalizeHubUrl(url)
          cred = await ensureCredential({
            config: { hub_token: '' },
            oauth: {
              code: pairCode,
              expectKey: pin,
              previousKey: appConfig.hub_key || null, // a different key than the one pinned before => needs the typed RE-PIN
              confirmedChange: repin === REPIN_PHRASE,
              also: WANT_HELPERS, // R4-03c: one code, one device group: app + device agent + voice
              insecure: Boolean(insecure),
              hubUrl: url,
              deviceName: os.hostname(),
              store: makeOAuthStore({ dir: P.configDir, hubUrl: url, safeStorage }),
              onPrompt: (p) => win.isDestroyed() || win.webContents.send('onboard:oauth-prompt', p),
              openUrl: (u) => /^https?:\/\//.test(u) && electronShell.openExternal(u),
            },
          })
        }
      } catch (err) {
        if (err.code === 'key_changed') return { ok: false, needsRepin: true, oldFingerprint: err.oldFingerprint, newFingerprint: err.newFingerprint, error: err.message }
        return { ok: false, error: err.message }
      }
      session = cred.session || null
      if (cred.oauth && session) {
        // hand each helper its own grant once (stdin), then forget it; a missing helper shows as "not installed"
        try {
          if (!companions) companions = createCompanions({ onState: (s) => win.isDestroyed() || win.webContents.send('onboard:helper', s) })
          startHelpers({
            companions,
            grants: session.takeAlsoGrants(),
            specs: helperSpecs({ P, python: pickPython(P), hubUrl: url }),
            hubId: session.hubId,
            hubKey: pin,
          })
        } catch (err) {
          console.warn('[iris] could not start helpers:', err.message)
        }
      }
      config = cfgLib.saveConfig(P, { role: 'remote', hub_url: url, hub_token: '', auth: 'oauth', onboarded: true, ...(cred.session && cred.session.hubId ? { hub_id: cred.session.hubId } : {}), ...(pin ? { hub_key: pin } : {}), ...(insecure ? { allow_insecure_hub: true } : {}) })
      return { ok: true, compat: await fetchCompat(app.getVersion(), url) }
    })

    ob.handle('onboard:hub-runtime', async () => {
      try {
        const r = await ensureRuntime({ runtimeDir: P.runtimeDir, lockFile: P.requirementsLock, onProgress: progress })
        return { ok: true, strategy: r.strategy, skipped: r.skipped }
      } catch (err) {
        return { ok: false, error: err.message }
      }
    })

    ob.handle('onboard:models', async () => {
      try {
        return { ok: true, ...(await runHubctl(P, ['models'])) }
      } catch (err) {
        return { ok: false, error: err.message }
      }
    })
    ob.handle('onboard:pull', async (_e, { model, confirmed }) => {
      if (confirmed !== true) return { ok: false, error: 'Download not confirmed' }
      if (!validModelName(model)) return { ok: false, error: 'That is not a valid model name.' }
      try {
        await runHubctl(P, ['pull', model, '--yes'], { timeoutMs: 4 * 3600 * 1000 })
        return { ok: true }
      } catch (err) {
        return { ok: false, error: err.message }
      }
    })
    // SP-07: disk space before the downloads, and the hardware tier. The tier CLI runs from the hub bundle with the
    // private runtime BEFORE the hub exists (fixed argv; the tier name is validated; nothing from the page is a path).
    ob.handle('onboard:precheck', () => {
      let dir = P.dataDir
      while (dir && !fs.existsSync(dir)) {
        const up = path.dirname(dir)
        if (up === dir) break
        dir = up
      }
      try {
        const st = fs.statfsSync(dir)
        return { ok: true, freeGb: (Number(st.bavail) * Number(st.bsize)) / 1024 ** 3 }
      } catch {
        return { ok: true, freeGb: null }
      }
    })
    const runTiers = (args) =>
      new Promise((resolve, reject) => {
        const py = pickPython(P)
        if (!py) return reject(new Error('The IRIS runtime is not installed yet.'))
        require('child_process').execFile(py, ['-m', 'hub.model_tiers', ...args], {
          cwd: P.hubBundle, windowsHide: true, timeout: 30000,
          env: { ...process.env, IRIS_HOME: P.dataDir, IRIS_ENV: 'production', PYTHONUTF8: '1' },
        }, (err, stdout, stderr) => {
          if (err) return reject(new Error(String(stderr || err.message).trim().slice(0, 300)))
          try { resolve(JSON.parse(String(stdout))) } catch { reject(new Error('Could not read the hardware report.')) }
        })
      })
    ob.handle('onboard:hardware', async () => {
      try { return { ok: true, ...(await runTiers(['--json'])) } } catch (err) { return { ok: false, error: err.message } }
    })
    ob.handle('onboard:tier', async (_e, { tier } = {}) => {
      if (!/^T[1-4]$/.test(String(tier))) return { ok: false, error: 'Unknown tier.' }
      try { return { ok: true, ...(await runTiers(['--apply', String(tier)])) } } catch (err) { return { ok: false, error: err.message } }
    })
    // R4-02c: find the owner's own hub (read-only probes; no code or token is sent).
    ob.handle('onboard:discover', async () => {
      try { return { ok: true, ...(await require('./lib/discover').discoverHubs({ ports: [7865, 7866] })) } } catch (err) { return { ok: false, error: err.message, hubs: [], tailscale: 'error' } }
    })
    // QA-LIVE-03: a typed address shows the same env badge and key fingerprint as the discovery list. A READ-ONLY probe of the
    // public identity endpoint (no code, no token), verified like discovery (signature over the host:port we dialed).
    ob.handle('onboard:probe', async (_e, { hubUrl, insecure } = {}) => {
      try {
        const url = cfgLib.normalizeHubUrl(normalizeHubUrl(String(hubUrl || ''), Boolean(insecure)))
        const { host, port } = urlHost(url)
        if (!host || !(hostIsPrivatePath(host) || insecure)) return { ok: false, error: 'not probed: not a Tailscale or local address' }
        const hub = await require('./lib/discover').probeHub({ ip: host, port: Number(port) || 7865 })
        if (!hub) return { ok: false, error: 'no IRIS hub answered with a valid signature at that address' }
        return { ok: true, hub: { name: hub.name, address: hub.address, env: hub.env, fingerprint: hub.fingerprint } }
      } catch (err) {
        return { ok: false, error: String((err && err.message) || err).slice(0, 200) }
      }
    })
    // R4-01c: the remote-access switch applies after a restart of the hub this wizard started.
    ob.handle('onboard:hub-restart', async () => {
      try { await hub(P).restart(); return { ok: true } } catch (err) { return { ok: false, error: err.message } }
    })
    ob.handle('onboard:open', (_e, url) => (EXTERNAL_ALLOW.has(url) ? electronShell.openExternal(url) : false))

    ob.handle('onboard:hub-finish', async (_e, { startAtLogin }) => {
      try {
        const st = await hub(P).start()
        // SA-AUTH-05: the hub's IRIS_TOKEN stays in the data dir (.env, %LOCALAPPDATA%); it is NEVER copied into the roaming
        // %APPDATA%\IRIS\config.json. This PC's own app authenticates with the loopback local-owner grant instead.
        config = cfgLib.saveConfig(P, {
          role: 'hub',
          hub_url: `ws://localhost:${st.port || 7865}/ws`,
          hub_token: '',
          onboarded: true,
          start_at_login: Boolean(startAtLogin),
        })
        if (startAtLogin) setStartAtLogin(app, true)
        session = null // sign in afresh to the hub just configured
        return { ok: true, message: st.message }
      } catch (err) {
        return { ok: false, error: err.message }
      }
    })

    // The hub's setup and pairing routes need its owner. On the hub PC this app is the hub's own local app, exactly as
    // the main window is after setup: its own revocable grant, never the hub's token. Only for a hub on this PC.
    const hubAuth = async () => {
      if (!session && config.role === 'hub' && !config.hub_token && cfgLib.isLocalUrl(config.hub_url)) {
        session = new OAuthSession({
          ...localKeys(P),
          localOwner: true,
          scope: 'client admin',
          hubUrl: config.hub_url,
          deviceName: config.device_name || os.hostname(),
          store: makeOAuthStore({ dir: P.configDir, hubUrl: config.hub_url, safeStorage }),
        })
      }
      const token = session ? await session.getAccessToken() : config.hub_token
      return token ? { Authorization: `Bearer ${token}` } : {}
    }

    // R2-12 W2: the wizard's only hub calls. Method + path must match this list exactly; nothing else is proxied.
    const SETUP_CALLS = new Set(['GET /api/setup/checklist', 'POST /api/setup/facts', 'PATCH /api/settings', 'GET /api/setup/remote_access', 'POST /api/setup/remote_access'])
    ob.handle('onboard:api', async (_e, req) => {
      const method = String(req && req.method).toUpperCase()
      const p = String(req && req.path)
      if (!SETUP_CALLS.has(`${method} ${p}`)) return { ok: false, error: 'not allowed' }
      // these calls carry admin rights: the one settings write is the owner's name, rebuilt here, so nothing else passes
      let body = (req && req.body) || {}
      if (method === 'PATCH') {
        if (typeof body.owner_name !== 'string') return { ok: false, error: 'not allowed' }
        body = { owner_name: body.owner_name }
      }
      try {
        const base = cfgLib.normalizeHubUrl(config.hub_url).replace(/^ws/, 'http').replace(/\/ws\/?$/, '')
        const res = await fetch(base + p, {
          method,
          headers: { 'Content-Type': 'application/json', ...(await hubAuth()) },
          body: method === 'GET' ? undefined : JSON.stringify(body),
          signal: AbortSignal.timeout(20000),
        })
        if (!res.ok) return { ok: false, error: `the hub answered ${res.status}` }
        return { ok: true, body: await res.json() }
      } catch (err) {
        return { ok: false, error: err.message }
      }
    })

    // R4-01c: the last step on the hub PC shows a pair code for the next device. Only this process knows the ticket id:
    // the page can mint one (hub role only), check it and cancel it, never name another ticket.
    let pairTicket = null
    const hubCall = async (method, p) => {
      const base = cfgLib.normalizeHubUrl(config.hub_url).replace(/^ws/, 'http').replace(/\/ws\/?$/, '')
      const res = await fetch(base + p, { method, headers: { 'Content-Type': 'application/json', ...(await hubAuth()) }, body: method === 'POST' ? '{}' : undefined, signal: AbortSignal.timeout(15000) })
      return { status: res.status, body: res.ok ? await res.json() : null }
    }
    const dropTicket = async () => {
      const id = pairTicket
      pairTicket = null
      if (id) try { await hubCall('DELETE', `/api/oauth/pair_tickets/${id}`) } catch { /* it expires in minutes anyway */ }
    }
    ob.handle('onboard:sas-words', (_e, { pubkey, code } = {}) => {
      const words = require('./lib/safety_words').pairingWords(String(pubkey || ''), String(code || ''))
      return words ? { ok: true, words } : { ok: false }
    })
    ob.handle('onboard:pair-code', async () => {
      if (config.role !== 'hub') return { ok: false, error: 'Only the PC that runs IRIS can show a code.' }
      try {
        await dropTicket()
        const r = await hubCall('POST', '/api/oauth/pair_tickets')
        if (r.status !== 200 || !r.body || typeof r.body.id !== 'string' || !/^[A-Za-z0-9_-]{6,64}$/.test(r.body.id)) return { ok: false, error: `the hub answered ${r.status}` }
        pairTicket = r.body.id
        const view = require('./onboarding-steps.js').pairCodeView(r.body)
        return view ? { ok: true, ...view, expiresAt: Number(r.body.expires_at) || null } : { ok: false, error: 'the hub sent a code this app does not understand' }
      } catch (err) {
        return { ok: false, error: err.message }
      }
    })
    ob.handle('onboard:pair-code-check', async () => {
      const id = pairTicket
      if (!id) return { ok: false, status: 'none' }
      try {
        await hubCall('POST', `/api/oauth/pair_tickets/${id}/heartbeat`)
        const r = await hubCall('GET', `/api/oauth/pair_tickets/${id}`)
        const st = r.body && ['waiting', 'connected', 'cancelled', 'expired'].includes(r.body.status) ? r.body.status : 'unknown'
        return { ok: true, status: st, device: st === 'connected' && typeof r.body.device_name === 'string' ? r.body.device_name.slice(0, 64) : null }
      } catch (err) {
        return { ok: false, status: 'unknown', error: err.message }
      }
    })
    ob.handle('onboard:pair-code-stop', async () => ({ ok: (await dropTicket(), true) }))

    ob.handle('onboard:done', async () => {
      await dropTicket()
      done = true
      win.close()
    })
    win.on('closed', () => {
      dropTicket()
      for (const ch of ['state', 'remote', 'hub-runtime', 'models', 'pull', 'open', 'hub-finish', 'api', 'done', 'precheck', 'hardware', 'tier', 'discover', 'probe', 'hub-restart', 'sas-words', 'pair-code', 'pair-code-check', 'pair-code-stop']) ipcMain.removeHandler(`onboard:${ch}`)
      if (!done) app.quit()
      resolve(config)
    })
    win.loadFile(path.join(__dirname, 'onboarding.html'))
  })
}

function stopHelpers() {
  if (companions) companions.stopAll()
}

module.exports = { stopHelpers, helperStates, registerProtocol, parseDeepLink, handleDeepLink, notify, hasTray, init, ensureOnboarded, updatesEnabled }
