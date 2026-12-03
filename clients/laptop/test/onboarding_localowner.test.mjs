// First-run setup on the hub PC: every owner route needs a credential, so the wizard signs in as the hub's own local
// app. shell.js is loaded for real; Electron, the hub controller and the hub are stand-ins (the mock hub listens on a
// port the OS picks and refuses an owner route without a token, as a real hub does). No real port, process or key store.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import Module, { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const require = createRequire(import.meta.url)
const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..')

const handlers = new Map()
let windows = []
class FakeWindow {
  constructor() {
    this.events = {}
    this.webContents = { id: 7, mainFrame: { url: '' }, isDestroyed: () => false, send() {}, on() {}, setWindowOpenHandler() {} }
    windows.push(this)
  }
  loadFile(p) { this.webContents.mainFrame.url = pathToFileURL(p).href }
  on(name, fn) { this.events[name] = fn }
  isDestroyed() { return false }
  close() { this.events.closed?.() }
}
const electron = {
  BrowserWindow: FakeWindow,
  ipcMain: { handle: (c, f) => handlers.set(c, f), on() {}, removeHandler: (c) => handlers.delete(c) },
  safeStorage: { isEncryptionAvailable: () => false },
  shell: { openExternal: () => true }, Tray: class {}, Menu: {}, nativeImage: {}, Notification: class {}, dialog: {},
}
const load = Module._load
Module._load = function (request, ...rest) {
  return request === 'electron' ? electron : load.call(this, request, ...rest)
}
let hubPort = 0 // where the stubbed hub start "listens"
require('../electron/lib/hubctl.js').hub = () => ({ start: async () => ({ port: hubPort, message: 'started' }) })
const shell = require('../electron/shell.js')
const cfgLib = require('../electron/lib/config.js')
const { resolvePaths } = require('../electron/lib/paths.js')

const OWNER_ROUTES = [
  ['GET', '/api/setup/checklist'], ['GET', '/api/setup/remote_access'], ['POST', '/api/setup/remote_access', { mode: 'off' }],
  ['POST', '/api/setup/facts', { facts: ['I like tea'], source: 'onboarding' }], ['PATCH', '/api/settings', { owner_name: 'Sam' }],
]

async function startMockHub() {
  const keys = crypto.generateKeyPairSync('ed25519')
  const secret = crypto.randomBytes(32).toString('base64url')
  const calls = []
  const pub = keys.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')
  const sign = (parts) => crypto.sign(null, Buffer.from(parts.join('|')), keys.privateKey).toString('base64url')
  const server = http.createServer((req, res) => {
    let raw = ''
    req.on('data', (c) => (raw += c))
    req.on('end', () => {
      const url = new URL(req.url, 'http://x')
      const body = raw ? JSON.parse(raw) : null
      calls.push({ method: req.method, path: url.pathname, body, auth: req.headers.authorization || '', local: req.headers['x-iris-local'] || '' })
      const send = (status, json) => res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(json))
      if (url.pathname === '/api/hub-identity') {
        const nonce = url.searchParams.get('nonce')
        const chan = url.searchParams.get('chan') || ''
        const host = String(req.headers.host).toLowerCase()
        return send(200, { hub_id: 'a'.repeat(32), pubkey: pub, sig: sign(['iris-hub-key-v1', nonce, host, '']), sig2: sign(['iris-hub-key-v2', nonce, host, chan, 'sas=1']), sas: 1, display_name: 'DESK', env: 'production' })
      }
      if (url.pathname === '/api/oauth/local_grant') {
        if (req.headers['x-iris-local'] !== secret) return send(403, { detail: 'Only the hub machine itself may use this' })
        return send(200, { access_token: 'at_local', refresh_token: 'rt_local', grant_id: 'g_local', expires_in: 900, hub_id: 'a'.repeat(32) })
      }
      if (req.headers.authorization !== 'Bearer at_local') return send(401, { detail: 'Unauthorized' })
      if (url.pathname === '/api/oauth/pair_tickets') return send(200, { id: 'ticket123', code: 'BCDF-GHJK', pairing_words: ['hipova', 'gazofo', 'nufuro', 'suzaru', 'pifisu', 'fakana'], listening_beyond_loopback: false })
      return send(200, { status: 'waiting', steps: {} })
    })
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  return {
    port: server.address().port, calls,
    // what a hub leaves in its data folder for the app on the same PC
    writeLocalKeys: (dir) => {
      fs.mkdirSync(dir, { recursive: true })
      fs.writeFileSync(path.join(dir, 'hub_signing.pub'), `${pub}\n`)
      fs.writeFileSync(path.join(dir, 'local_owner.key'), `${secret}\n`)
    },
    secret,
    close: () => new Promise((r) => { server.closeAllConnections(); server.close(() => r()) }),
  }
}

async function withWizard(run) {
  handlers.clear()
  windows = []
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'iris-wiz-'))
  const hub = await startMockHub()
  hubPort = hub.port
  const P = resolvePaths({ env: { IRIS_CONFIG_DIR: path.join(dir, 'cfg'), IRIS_HOME: path.join(dir, 'home') }, appPath: ROOT })
  const app = { getVersion: () => '1.0.0', quit() {}, isPackaged: false, setLoginItemSettings() {} }
  const done = shell.ensureOnboarded({ app, P, cfgLib, appConfig: { ...cfgLib.DEFAULTS } })
  const frame = { url: pathToFileURL(path.join(ROOT, 'electron', 'onboarding.html')).href }
  const invoke = async (name, arg) => handlers.get(`onboard:${name}`)({ sender: { id: 7, mainFrame: frame }, senderFrame: frame }, arg)
  try {
    await run({ P, invoke }, hub)
  } finally {
    windows[0].close()
    await done
    await hub.close()
    fs.rmSync(dir, { recursive: true, force: true })
  }
}

test("the hub PC: setup asks as the hub's own local app, with its own grant and never the hub token", () => withWizard(async (w, hub) => {
  hub.writeLocalKeys(w.P.dataDir)
  assert.equal((await w.invoke('hub-finish', {})).ok, true)
  for (const [method, p, body] of OWNER_ROUTES) {
    const r = await w.invoke('api', { method, path: p, body })
    assert.equal(r.ok, true, `${method} ${p}: ${r.error}`)
  }
  assert.equal((await w.invoke('pair-code')).ok, true)
  const grants = hub.calls.filter((c) => c.path === '/api/oauth/local_grant')
  assert.deepEqual([grants.length, grants[0].body.scope, grants[0].local], [1, 'client admin', hub.secret])
  assert.ok(hub.calls.filter((c) => /^\/api\/(setup|settings|oauth\/pair_tickets)/.test(c.path)).every((c) => c.auth === 'Bearer at_local'))
  assert.equal(cfgLib.loadConfig(w.P).config.hub_token, '')
  assert.doesNotMatch(fs.readFileSync(w.P.configFile, 'utf8'), /at_local|rt_local/)
}))

test("the setup page's settings call carries the owner name and nothing else", () => withWizard(async (w, hub) => {
  hub.writeLocalKeys(w.P.dataDir)
  assert.equal((await w.invoke('hub-finish', {})).ok, true)
  const patch = (body) => w.invoke('api', { method: 'PATCH', path: '/api/settings', body })
  assert.equal((await patch({ owner_name: 'Sam', allow_autonomous_exec: true, proactive_enabled: true })).ok, true)
  for (const body of [{ allow_autonomous_exec: true }, { owner_name: { nested: true } }, undefined]) {
    assert.deepEqual(await patch(body), { ok: false, error: 'not allowed' })
  }
  assert.deepEqual(hub.calls.filter((c) => c.path === '/api/settings').map((c) => c.body), [{ owner_name: 'Sam' }])
}))

test("the local owner key is never sent to a service that is not this user's hub", () => withWizard(async (w, hub) => {
  const other = await startMockHub()
  try {
    other.writeLocalKeys(w.P.dataDir) // the files belong to another hub than the one on the port
    await w.invoke('hub-finish', {})
    const r = await w.invoke('api', { method: 'GET', path: '/api/setup/checklist' })
    assert.equal(r.ok, false)
    assert.match(r.error, /not the hub installed for this user/)
    assert.ok(hub.calls.every((c) => !c.local && c.path !== '/api/oauth/local_grant'))
  } finally {
    await other.close()
  }
}))
