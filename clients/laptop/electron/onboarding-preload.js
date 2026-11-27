const { contextBridge, ipcRenderer } = require('electron')

const call = (ch) => (arg) => ipcRenderer.invoke(`onboard:${ch}`, arg)

contextBridge.exposeInMainWorld('onboard', {
  state: call('state'),
  remote: call('remote'),
  hubRuntime: call('hub-runtime'),
  models: call('models'),
  pull: call('pull'),
  open: call('open'),
  hubFinish: call('hub-finish'),
  precheck: call('precheck'),
  hardware: call('hardware'),
  tier: call('tier'),
  discover: call('discover'),
  probe: call('probe'), // read-only identity probe of the typed address (env badge + key fingerprint)
  hubRestart: call('hub-restart'),
  done: call('done'),
  sasWords: call('sas-words'), // six words from the hub key + the typed code (computed in the main process)
  pairCode: call('pair-code'), // hub PC only: a code for the next device (the main process owns the ticket)
  pairCodeCheck: call('pair-code-check'),
  pairCodeStop: call('pair-code-stop'),
  api: call('api'), // allow-listed hub setup calls only; the main process adds the credential
  onOAuthPrompt: (cb) => {
    const h = (_e, p) => cb(p)
    ipcRenderer.on('onboard:oauth-prompt', h)
    return () => ipcRenderer.removeListener('onboard:oauth-prompt', h)
  },
  onProgress: (cb) => {
    const h = (_e, p) => cb(p)
    ipcRenderer.on('onboard:progress', h)
    return () => ipcRenderer.removeListener('onboard:progress', h)
  },
})
