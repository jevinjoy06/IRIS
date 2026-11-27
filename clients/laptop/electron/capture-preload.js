const { contextBridge, ipcRenderer } = require('electron')

// The capture window gets exactly these: a local chip guess, submit, undo, close. No config, no tokens.
contextBridge.exposeInMainWorld('irisCapture', {
  // The chip guess runs in the main process (sandboxed preloads cannot require local modules).
  preview: (text) => ipcRenderer.sendSync('iris:capture-preview', String(text || '')),
  submit: (text) => ipcRenderer.invoke('iris:capture-submit', String(text || '')),
  undo: (id) => ipcRenderer.invoke('iris:capture-undo', Number(id)),
  close: () => ipcRenderer.send('iris:capture-close'),
  onReset: (cb) => {
    const h = () => cb()
    ipcRenderer.on('iris:capture-reset', h)
    return () => ipcRenderer.removeListener('iris:capture-reset', h)
  },
})
