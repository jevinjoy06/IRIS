// IPC sender validation (defence in depth). Every ipcMain channel is only meant for IRIS's own page in its own
// top frame. A handler that runs for any other sender (a subframe, a navigated-away page, another window) would
// hand out tokens or post to the hub on behalf of foreign content, so each registration is wrapped.

// isTrustedEvent(e, { allowUrl, webContents }) -> boolean
//  - e.senderFrame must be the sender's main frame (no subframes),
//  - its URL must satisfy allowUrl (the window's own page),
//  - when `webContents()` is given, the sender must be exactly that window.
function isTrustedEvent(e, { allowUrl, webContents } = {}) {
  try {
    const frame = e && e.senderFrame
    const sender = e && e.sender
    if (!frame || !sender || frame !== sender.mainFrame) return false
    if (typeof allowUrl !== 'function' || !allowUrl(String(frame.url || ''))) return false
    if (typeof webContents === 'function') {
      const wc = webContents()
      if (!wc || wc.isDestroyed?.() || sender.id !== wc.id) return false
    }
    return true
  } catch {
    return false
  }
}

// guardIpc(ipcMain, trusted) -> { handle, on, removeHandler } with the same call shapes as ipcMain, but the
// listener only runs when trusted(e) is true. Untrusted invoke() rejects; untrusted sendSync() gets null.
function guardIpc(ipcMain, trusted) {
  return {
    handle: (channel, fn) =>
      ipcMain.handle(channel, (e, ...args) => {
        if (!trusted(e)) throw new Error('untrusted sender')
        return fn(e, ...args)
      }),
    on: (channel, fn) =>
      ipcMain.on(channel, (e, ...args) => {
        if (!trusted(e)) {
          e.returnValue = null
          return undefined
        }
        return fn(e, ...args)
      }),
    removeHandler: (channel) => ipcMain.removeHandler(channel),
  }
}

module.exports = { isTrustedEvent, guardIpc }
