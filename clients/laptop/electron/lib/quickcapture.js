// R2-02 Q3: the Ctrl+Shift+Space quick-capture window. A tiny frameless always-on-top input; Enter sends the text to the
// hub's POST /api/capture (owner token, same as the main window), the answer is shown as a chip with an Undo.
// Everything Electron-specific is injected so the logic is testable without a display.
const { previewChip } = require('./capturePreview')
const { isTrustedEvent, guardIpc } = require('./ipcguard')
const { pathToFileURL } = require('url')
const ACCELERATOR = 'Control+Shift+Space'
const MAX_TEXT = 1000
const TIMEOUT_MS = 10000

function httpBase(wsUrl) {
  try {
    const u = new URL(wsUrl)
    u.protocol = u.protocol === 'wss:' ? 'https:' : 'http:'
    u.pathname = ''
    u.search = ''
    u.hash = ''
    return u.toString().replace(/\/$/, '')
  } catch {
    return null
  }
}

function createQuickCapture({ BrowserWindow, globalShortcut, screen, getHubUrl, getToken, fetchImpl = fetch, htmlPath, preloadPath, accelerator = ACCELERATOR, log = () => {} }) {
  let win = null

  async function call(path, method, body) {
    const base = httpBase((await getHubUrl()) || '')
    if (!base) return { ok: false, error: 'No hub address is configured.' }
    const headers = { 'Content-Type': 'application/json' }
    let token = ''
    try {
      token = (await getToken?.()) || ''
    } catch {
      token = ''
    }
    if (token) headers.Authorization = `Bearer ${token}`
    try {
      const res = await fetchImpl(base + path, {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(TIMEOUT_MS),
      })
      const data = await res.json().catch(() => null)
      if (!res.ok) return { ok: false, error: res.status === 401 || res.status === 403 ? 'This device is not signed in to the hub.' : `The hub said no (${res.status}).` }
      return { ok: true, data }
    } catch {
      return { ok: false, error: 'Could not reach the hub.' }
    }
  }

  async function submit(text) {
    if (typeof text !== 'string' || !text.trim()) return { ok: false, error: 'Type something to capture.' }
    if (text.length > MAX_TEXT) return { ok: false, error: `Too long (limit ${MAX_TEXT} characters).` }
    const r = await call('/api/capture', 'POST', { text: text.trim(), source: 'hotkey' })
    if (!r.ok) return r
    const ok = Boolean(r.data?.ok)
    return { ok, capture: r.data?.capture || null, error: ok ? null : 'It was captured but could not be filed. Check the Inbox.' }
  }

  async function undo(id) {
    if (!Number.isInteger(id) || id < 1) return { ok: false, error: 'Nothing to undo.' }
    const r = await call(`/api/capture/${id}/undo`, 'POST')
    return r.ok ? { ok: Boolean(r.data?.ok), capture: r.data?.capture || null } : r
  }

  function position() {
    const { workArea } = screen.getDisplayNearestPoint(screen.getCursorScreenPoint())
    const width = Math.min(560, workArea.width)
    return { width, height: 150, x: workArea.x + Math.round((workArea.width - width) / 2), y: workArea.y + Math.round(workArea.height * 0.22) }
  }

  function hide() {
    if (win && !win.isDestroyed() && win.isVisible()) win.hide()
  }

  function show() {
    if (win && !win.isDestroyed()) {
      win.setBounds(position())
      win.show()
      win.focus()
      win.webContents.send('iris:capture-reset')
      return win
    }
    win = new BrowserWindow({
      ...position(), frame: false, resizable: false, minimizable: false, maximizable: false, skipTaskbar: true,
      alwaysOnTop: true, show: false, backgroundColor: '#0b0d13', title: 'IRIS quick capture',
      // Own tiny preload (no config, no tokens); no DevTools so a page script can never reach the bridge.
      webPreferences: { preload: preloadPath, contextIsolation: true, nodeIntegration: false, sandbox: true, devTools: false },
    })
    win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
    win.webContents.on('will-navigate', (e) => e.preventDefault())
    win.once('ready-to-show', () => { win.show(); win.focus() })
    win.on('blur', hide)
    win.on('closed', () => { win = null })
    win.loadFile(htmlPath)
    return win
  }

  function register(rawIpc) {
    // only the quick-capture page, in its own window's top frame, may use these channels
    const ipc = guardIpc(rawIpc, (e) => isTrustedEvent(e, {
      allowUrl: (u) => u === pathToFileURL(htmlPath).href,
      webContents: () => win && win.webContents,
    }))
    ipc.handle('iris:capture-submit', (_e, text) => submit(text))
    ipc.handle('iris:capture-undo', (_e, id) => undo(id))
    ipc.on('iris:capture-close', hide)
    ipc.on('iris:capture-preview', (e, text) => { e.returnValue = previewChip(String(text || '').slice(0, MAX_TEXT)) })
    const ok = globalShortcut.register(accelerator, show)
    if (!ok) log(`${accelerator} is taken by another app; quick capture hotkey disabled`)
    return ok
  }

  return { register, show, hide, submit, undo, accelerator }
}

module.exports = { createQuickCapture, ACCELERATOR, MAX_TEXT, httpBase }
