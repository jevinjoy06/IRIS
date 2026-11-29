// SA-AUTH-05 / SA-AUTH-07 fixes in the Electron client (no Electron needed: pure modules).
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { OAuthSession, OAuthError } = require('../electron/oauth_core.js')
const cfg = require('../electron/lib/config.js')
const { resolvePaths } = require('../electron/lib/paths.js')
const { assertIsolated } = require('../electron/lib/e2eguard.js')
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'iris-fixauth-'))

function session(url, { insecure = false } = {}) {
  const calls = []
  const store = { saved: { refresh_token: 'irt_secret', grant_id: 'g' }, load() { return this.saved }, save(v) { this.saved = v }, clear() { this.saved = null } }
  const s = new OAuthSession({
    hubUrl: url,
    insecure,
    store,
    fetchImpl: async (u, o) => {
      calls.push([u, o])
      return { status: 200, json: async () => ({ access_token: 'iat1.x', refresh_token: 'irt_new', expires_in: 900 }) }
    },
  })
  return { s, calls }
}

test('SA-AUTH-05: a refresh token is never POSTed in cleartext to a public address, even though pairing is long done', async () => {
  const { s, calls } = session('ws://203.0.113.9:7865/ws')
  await assert.rejects(() => s.getAccessToken(), (e) => e instanceof OAuthError && e.code === 'insecure_hub')
  assert.equal(calls.length, 0)
  await assert.rejects(() => s._refresh('irt_secret'), (e) => e.code === 'insecure_hub')
  await s.logout() // forgets the credential locally, but the revoke POST is not sent in the clear
  assert.equal(calls.length, 0)
})

test('SA-AUTH-05: loopback, Tailscale and wss still refresh; an explicit insecure session may', async () => {
  for (const url of ['ws://127.0.0.1:7865/ws', 'ws://100.64.0.2:7865/ws', 'wss://hub.example.com/ws', 'ws://box.tail1234.ts.net:7865/ws']) {
    const { s, calls } = session(url)
    await s._refresh('irt_secret')
    assert.equal(calls.length, 1, url)
  }
  const { s, calls } = session('ws://203.0.113.9:7865/ws', { insecure: true })
  await s._refresh('irt_secret')
  assert.equal(calls.length, 1)
})

test('SA-AUTH-05: a clear owner token in config.json is scrubbed once (remote device pairs again, hub PC keeps its local grant)', () => {
  const d = tmp()
  const p = { configFile: path.join(d, 'config.json') }
  fs.writeFileSync(p.configFile, JSON.stringify({ schema: 2, role: 'remote', hub_url: 'ws://100.64.0.5:7865/ws', hub_token: 'owner-secret-0123456789', onboarded: true }))
  const r = cfg.scrubClearToken(p)
  assert.deepEqual({ scrubbed: r.scrubbed, needsPairing: r.needsPairing }, { scrubbed: true, needsPairing: true })
  const after = JSON.parse(fs.readFileSync(p.configFile, 'utf8'))
  assert.equal(after.hub_token, '')
  assert.equal(after.onboarded, false)
  assert.ok(after.legacy_token_scrubbed)
  assert.equal(JSON.stringify(after).includes('owner-secret'), false)
  assert.equal(cfg.scrubClearToken(p).scrubbed, false, 'second run: nothing left, so no second notice')

  const hubCfg = { configFile: path.join(d, 'hub.json') }
  fs.writeFileSync(hubCfg.configFile, JSON.stringify({ schema: 2, role: 'hub', hub_url: 'ws://localhost:7865/ws', hub_token: 'owner-secret-0123456789', onboarded: true }))
  const h = cfg.scrubClearToken(hubCfg)
  assert.equal(h.scrubbed, true)
  assert.equal(h.needsPairing, false)
  const hubAfter = JSON.parse(fs.readFileSync(hubCfg.configFile, 'utf8'))
  assert.equal(hubAfter.onboarded, true)
  assert.equal(hubAfter.hub_token, '')
})

test('SA-AUTH-05: the e2e switch keeps a test token; no file means nothing to scrub', () => {
  const d = tmp()
  const p = { configFile: path.join(d, 'config.json') }
  assert.equal(cfg.scrubClearToken(p).scrubbed, false)
  fs.writeFileSync(p.configFile, JSON.stringify({ hub_token: 'x'.repeat(40), hub_url: 'ws://127.0.0.1:7899/ws' }))
  assert.equal(cfg.scrubClearToken(p, { keep: true }).scrubbed, false)
  assert.equal(JSON.parse(fs.readFileSync(p.configFile, 'utf8')).hub_token.length, 40)
})

test('SA-AUTH-05: the shell no longer writes an owner token into config.json and has no pasted-token path', () => {
  const shell = fs.readFileSync(new URL('../electron/shell.js', import.meta.url), 'utf8')
  assert.doesNotMatch(shell, /hub_token:\s*token\b/)
  assert.doesNotMatch(shell, /readHubToken/)
  assert.doesNotMatch(shell, /pasted: token/)
  assert.match(shell, /hub_token: ''/)
})

test('SA-AUTH-07: the in-tree legacy config is NOT migrated into a real user config without the explicit flag', () => {
  const d = tmp()
  const legacy = path.join(d, 'tree', 'config.json')
  fs.mkdirSync(path.dirname(legacy), { recursive: true })
  fs.writeFileSync(legacy, JSON.stringify({ hub_url: 'ws://127.0.0.1:7899/ws', hub_token: 'e2e-token', device_name: 'e2e-electron' }))
  const real = { configFile: path.join(d, 'real', 'config.json'), legacyConfig: legacy, isolated: false, allowLegacyMigration: false }
  const r = cfg.loadConfig(real)
  assert.equal(r.legacyRefused, true)
  assert.equal(r.migrated, false)
  assert.equal(r.config.hub_url, 'ws://localhost:7865/ws')
  assert.equal(fs.existsSync(real.configFile), false, 'nothing may be written to the real config')
  const flagged = cfg.loadConfig({ ...real, allowLegacyMigration: true })
  assert.equal(flagged.migrated, true)
})

test('SA-AUTH-07: resolvePaths marks an IRIS_CONFIG_DIR run as isolated and reads the explicit flag', () => {
  const base = { platform: 'win32', appPath: 'C:\\repo\\clients\\laptop', homeDir: 'C:\\Users\\u', env: { APPDATA: 'C:\\Users\\u\\AppData\\Roaming', LOCALAPPDATA: 'C:\\Users\\u\\AppData\\Local' } }
  assert.equal(resolvePaths(base).isolated, false)
  assert.equal(resolvePaths({ ...base, env: { ...base.env, IRIS_CONFIG_DIR: 'C:\\t\\c' } }).isolated, true)
  assert.equal(resolvePaths({ ...base, env: { ...base.env, IRIS_MIGRATE_LEGACY_CONFIG: '1' } }).allowLegacyMigration, true)
})

test('SA-AUTH-07: an e2e run is refused unless IRIS_CONFIG_DIR and IRIS_HOME are temp dirs, never the real ones', () => {
  const env = { APPDATA: 'C:\\Users\\u\\AppData\\Roaming', LOCALAPPDATA: 'C:\\Users\\u\\AppData\\Local', IRIS_E2E: '1' }
  const win = { platform: 'win32', homeDir: 'C:\\Users\\u' }
  assert.match(assertIsolated({ env, ...win }), /must set IRIS_CONFIG_DIR/)
  assert.match(assertIsolated({ env: { ...env, IRIS_CONFIG_DIR: 'C:\\Users\\u\\AppData\\Roaming\\IRIS', IRIS_HOME: 'C:\\tmp\\h' }, ...win }), /real user IRIS directory/)
  assert.match(assertIsolated({ env: { ...env, IRIS_CONFIG_DIR: 'C:\\tmp\\c', IRIS_HOME: 'c:\\users\\u\\appdata\\local\\iris\\logs' }, ...win }), /real user IRIS directory/)
  assert.equal(assertIsolated({ env: { ...env, IRIS_CONFIG_DIR: 'C:\\tmp\\c', IRIS_HOME: 'C:\\tmp\\h' }, ...win }), null)
  assert.equal(assertIsolated({ env: { APPDATA: env.APPDATA }, ...win }), null, 'a normal (non-e2e) run is not affected')
})

test('SA-AUTH-07: main.js wires the guard, the explicit flag and the scrub before the config is loaded', () => {
  const main = fs.readFileSync(new URL('../electron/main.js', import.meta.url), 'utf8')
  const guard = main.indexOf("require('./lib/e2eguard').assertIsolated()")
  const scrub = main.indexOf('cfgLib.scrubClearToken')
  const load = main.indexOf('let appConfig = cfgLib.loadConfig(P).config')
  assert.ok(guard > 0 && scrub > guard && load > scrub)
  assert.match(main, /--migrate-legacy-config/)
})

test('a source checkout set up as the hub skips the installer wizard without migrating any address or token', () => {
  const d = tmp()
  const legacy = path.join(d, 'clients', 'laptop', 'config.json')
  fs.mkdirSync(path.dirname(legacy), { recursive: true })
  fs.mkdirSync(path.join(d, 'hub'))
  fs.writeFileSync(legacy, JSON.stringify({ hub_url: 'ws://127.0.0.1:7899/ws', hub_token: 'e2e-token' }))
  const p = { mode: 'dev', hubBundle: d, configFile: path.join(d, 'real', 'config.json'), legacyConfig: legacy, isolated: false, allowLegacyMigration: false }
  assert.equal(cfg.loadConfig(p).config.onboarded, false, 'not set up yet: the wizard still shows')
  fs.writeFileSync(path.join(d, '.iris-role'), 'hub\n')
  const r = cfg.loadConfig(p).config
  assert.deepEqual([r.onboarded, r.role, r.hub_url, r.hub_token], [true, 'hub', 'ws://localhost:7865/ws', ''])
  assert.equal(fs.existsSync(p.configFile), false, 'nothing is written')
  fs.writeFileSync(path.join(d, 'hub', ['', 'env'].join('.')), '# HUB_PORT=1\nHUB_PORT=7890\n')
  assert.equal(cfg.sourceHubDefaults(p, {}).hub_url, 'ws://localhost:7890/ws')
  assert.equal(cfg.sourceHubDefaults(p, { HUB_PORT: '7891' }).hub_url, 'ws://localhost:7891/ws')
  for (const off of [{ ...p, isolated: true }, { ...p, mode: 'packaged' }]) assert.equal(cfg.sourceHubDefaults(off, {}), null)
  fs.writeFileSync(path.join(d, '.iris-role'), 'client\n')
  assert.equal(cfg.sourceHubDefaults(p, {}), null, 'a second device still pairs')
})
