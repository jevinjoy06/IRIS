// The setup window's own main-process calls against a REAL hub, started by the real hubctl. Used by
// tests/test_wizard_real_hub.py, which makes the throwaway folders, runtime and environment and stops the hub after.
// Electron is a stand-in without an OS credential store; nothing else is replaced. Prints one JSON object.
//   node realhub-driver.mjs <clients/laptop of the code under test>      (IRIS_HOME and IRIS_CONFIG_DIR set)
import fs from 'node:fs'
import path from 'node:path'
import Module, { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

const app = path.resolve(process.argv[2])
const require = createRequire(path.join(app, 'package.json'))
const lib = (f) => require(path.join(app, 'electron', f))

const handlers = new Map()
class FakeWindow {
  constructor() {
    this.events = {}
    this.webContents = { id: 1, mainFrame: { url: '' }, isDestroyed: () => false, send() {}, on() {}, setWindowOpenHandler() {} }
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
  shell: { openExternal: async () => true, openPath: async () => '' },
  Tray: class {}, Menu: {}, nativeImage: {}, Notification: class {}, dialog: {},
}
const load = Module._load
Module._load = function (request, ...rest) {
  return request === 'electron' ? electron : load.call(this, request, ...rest)
}

if (!process.env.IRIS_HOME || !process.env.IRIS_CONFIG_DIR) throw new Error('IRIS_HOME and IRIS_CONFIG_DIR must be set to throwaway folders')
const cfgLib = lib('lib/config.js')
const P = lib('lib/paths.js').resolvePaths({ appPath: app })
const version = require(path.join(app, 'package.json')).version
lib('shell.js').ensureOnboarded({ app: { getVersion: () => version, quit() {}, isPackaged: false, setLoginItemSettings() {} }, P, cfgLib, appConfig: { ...cfgLib.DEFAULTS } })
const page = pathToFileURL(path.join(app, 'electron', 'onboarding.html')).href
const frame = { url: page }
const invoke = async (name, arg) => handlers.get(`onboard:${name}`)({ sender: { id: 1, mainFrame: frame }, senderFrame: frame }, arg)

const out = {}
out.finish = await invoke('hub-finish', { startAtLogin: false })
if (out.finish.ok) {
  // what a caller without a credential gets: proves authentication is on
  out.anonymous = (await fetch(`http://127.0.0.1:${new URL(JSON.parse(fs.readFileSync(P.configFile, 'utf8')).hub_url).port}/api/setup/checklist`)).status
  out.checklist = await invoke('api', { method: 'GET', path: '/api/setup/checklist' })
  out.reach = await invoke('api', { method: 'GET', path: '/api/setup/remote_access' })
  // "off" only: turning the switch on would make this throwaway hub listen on the tailnet
  out.reachOff = await invoke('api', { method: 'POST', path: '/api/setup/remote_access', body: { mode: 'off' } })
  // the "About you" step: the owner's name and facts
  out.name = await invoke('api', { method: 'PATCH', path: '/api/settings', body: { owner_name: 'Sam' } })
  out.facts = await invoke('api', { method: 'POST', path: '/api/setup/facts', body: { facts: ['I like green tea'], source: 'onboarding' } })
  out.pair = await invoke('pair-code')
  out.pairCheck = await invoke('pair-code-check')
  out.pairStop = await invoke('pair-code-stop')
}
// what the main window does right after setup (and after the app is reopened): the same local-owner sign-in
if (out.finish.ok) {
  try {
    const { OAuthSession } = lib('oauth_core.js')
    const read = (f) => () => fs.readFileSync(path.join(P.dataDir, f), 'utf8').trim()
    const saved = {}
    const url = JSON.parse(fs.readFileSync(P.configFile, 'utf8')).hub_url
    const main = new OAuthSession({ localOwner: true, scope: 'client admin', hubUrl: url, deviceName: 'main window', localHubKey: read('hub_signing.pub'), localSecret: read('local_owner.key'), store: { load: () => saved.v || null, save: (v) => (saved.v = v), clear: () => delete saved.v } })
    const base = url.replace(/^ws/, 'http').replace(/\/ws\/?$/, '')
    const res = await fetch(`${base}/api/setup/checklist`, { headers: { Authorization: `Bearer ${await main.getAccessToken()}` } })
    out.mainApp = { status: res.status }
  } catch (err) {
    out.mainApp = { error: String(err.message).slice(0, 300) }
  }
}
if (out.pair?.ok) out.pair = { ok: true, words: out.pair.words.length, codeShape: /^[A-Z]{4}-[A-Z]{4}$/.test(out.pair.code) }
try { out.config = JSON.parse(fs.readFileSync(P.configFile, 'utf8')) } catch { out.config = null }
out.configDirFiles = fs.existsSync(P.configDir) ? fs.readdirSync(P.configDir).sort() : []
process.stdout.write(`\nREALHUB ${JSON.stringify(out)}\n`)
process.exit(0)
