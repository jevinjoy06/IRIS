const { contextBridge, ipcRenderer } = require('electron')

// Config lives in %APPDATA%/IRIS/config.json and is owned by the main process
// (electron/lib/config.js); the preload only receives the renderer-safe view of it.
let config = {}
try {
  config = ipcRenderer.sendSync('iris:get-config') || {}
} catch (err) {
  console.warn('[iris] could not load config from main process:', err.message)
}

contextBridge.exposeInMainWorld('irisConfig', {
  hubUrl: config.hubUrl || 'ws://localhost:7865/ws',
  // hostname comes from the main process: a sandboxed preload cannot load node built-ins.
  hostname: config.hostname || '',
  hubUrls: config.hubUrls || null,
  hubId: config.hubId || null,
  allowLan: Boolean(config.allowLan),
  lanSubnets: config.lanSubnets || [],
  deviceName: config.deviceName || null,
  role: config.role || null,
  auth: config.hasToken ? 'token' : config.auth === 'oauth' ? 'oauth' : 'none',
})

// OAuth device pairing lives in the main process; the renderer only ever gets short-lived access tokens.
contextBridge.exposeInMainWorld('irisAuth', {
  getToken: () => ipcRenderer.invoke('iris:oauth-token'),
  status: () => ipcRenderer.invoke('iris:oauth-status'),
  getPrompt: () => ipcRenderer.invoke('iris:oauth-prompt'),
  invalidate: () => ipcRenderer.invoke('iris:oauth-invalidate'),
  logout: () => ipcRenderer.invoke('iris:oauth-logout'),
  onPrompt: (cb) => {
    const handler = (_e, p) => cb(p)
    ipcRenderer.on('iris:oauth-prompt', handler)
    return () => ipcRenderer.removeListener('iris:oauth-prompt', handler)
  },
})

// R4-04a: connection diagnosis (read-only checks run in the main process).
contextBridge.exposeInMainWorld('irisNet', {
  diagnose: (ctx) => ipcRenderer.invoke('iris:netdiag', ctx),
  openTailscale: () => ipcRenderer.invoke('iris:open-tailscale'),
  repair: () => ipcRenderer.invoke('iris:repair'),
})

contextBridge.exposeInMainWorld('irisWindow', {
  getMode: () => ipcRenderer.invoke('iris:get-mode'),
  setMode: (mode) => ipcRenderer.send('iris:set-mode', mode),
  togglePin: () => ipcRenderer.invoke('iris:toggle-pin'),
  minimize: () => ipcRenderer.send('iris:minimize'),
  close: () => ipcRenderer.send('iris:close'),
  onToggleMode: (cb) => {
    const handler = () => cb()
    ipcRenderer.on('iris:toggle-mode', handler)
    return () => ipcRenderer.removeListener('iris:toggle-mode', handler)
  },
})

// R3-02b: the presence-key chord (main process) reaches the renderer as a bare signal, never a card id.
contextBridge.exposeInMainWorld('irisPresence', {
  onKey: (cb) => {
    const handler = () => cb()
    ipcRenderer.on('iris:presence-key', handler)
    return () => ipcRenderer.removeListener('iris:presence-key', handler)
  },
})

// OS notifications for urgent proactive cards (main process owns the Notification).
contextBridge.exposeInMainWorld('irisNotify', {
  show: (p) => ipcRenderer.send('iris:notify', { id: p?.id, title: p?.title, body: p?.body }),
  onClick: (cb) => {
    const handler = (_e, id) => cb(id)
    ipcRenderer.on('iris:notify-click', handler)
    return () => ipcRenderer.removeListener('iris:notify-click', handler)
  },
})

contextBridge.exposeInMainWorld('irisConfirmToast', {
  show: (c) => ipcRenderer.send('iris:confirm-toast', { requestId: c?.requestId, tool: c?.tool, risk: c?.risk, pendingCount: c?.pendingCount, foreverGated: c?.foreverGated }),
  onAnswer: (cb) => {
    const handler = (_e, a) => cb(a)
    ipcRenderer.on('iris:confirm-toast-answer', handler)
    return () => ipcRenderer.removeListener('iris:confirm-toast-answer', handler)
  },
})

// NF-09 alarms: the renderer forwards the hub's alarm snapshots; the main process owns the local timers.
contextBridge.exposeInMainWorld('irisAlarms', {
  sync: (list) => ipcRenderer.send('iris:alarms-sync', Array.isArray(list) ? list : []),
  action: (id, action, minutes) => ipcRenderer.invoke('iris:alarm-action', { id, action, minutes }),
  onRing: (cb) => {
    const handler = (_e, a) => cb(a)
    ipcRenderer.on('iris:alarm-ring', handler)
    return () => ipcRenderer.removeListener('iris:alarm-ring', handler)
  },
})

// R2-07 look-at-this-window: the main process owns the hotkey and the capture. The page only hears THAT it happened
// (state, window title, message); the picture itself is not passed to the page in this build.
contextBridge.exposeInMainWorld('irisLook', {
  onLook: (cb) => {
    const handler = (_e, ev) => cb({ state: String(ev?.state || ''), window: String(ev?.window || ''), message: String(ev?.message || '') })
    ipcRenderer.on('iris:look', handler)
    return () => ipcRenderer.removeListener('iris:look', handler)
  },
})

// R2-13 About page: update status and a manual check (both report "off" until installers are signed).
contextBridge.exposeInMainWorld('irisUpdates', {
  status: () => ipcRenderer.invoke('iris:updates-status'),
  check: () => ipcRenderer.invoke('iris:updates-check'),
})

// Install/runtime info and version-compat warnings (packaged app only has most of this).
contextBridge.exposeInMainWorld('irisApp', {
  info: () => ipcRenderer.invoke('iris:app-info'),
  compat: () => ipcRenderer.invoke('iris:compat'),
  onCompat: (cb) => {
    const handler = (_e, c) => cb(c)
    ipcRenderer.on('iris:compat', handler)
    return () => ipcRenderer.removeListener('iris:compat', handler)
  },
})

// Live view (docs/LIVE-VIEW.md): a narrow bridge. fetch = allow-listed GET for hls streams that block cross-origin reads
// (the main process re-checks the origin); setActive = "a live tile is on screen" (Ctrl+Shift+L then refuses);
// confirmHost = native confirmation before an owner-added host is allowed. No frames or pixels ever cross this bridge.
contextBridge.exposeInMainWorld('irisLive', {
  fetch: (url) => ipcRenderer.invoke('iris:live-fetch', String(url)),
  setActive: (on) => ipcRenderer.send('iris:live-active', on === true),
  confirmHost: (host, requester) => ipcRenderer.invoke('iris:live-confirm-host', String(host), String(requester ?? '').slice(0, 80)),
})
