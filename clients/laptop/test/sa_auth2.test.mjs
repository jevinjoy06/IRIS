// SA-AUTH2 fixes in the Electron client (docs/security/review-auth-prod-2.md): SA2-03 (421 host refusal), SA2-04 (e2e guard),
// SA2-05 (clear-token scrub must not de-onboard a device that is already paired). Pure modules, no Electron.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { OAuthSession, OAuthError } = require('../electron/oauth_core.js')
const cfg = require('../electron/lib/config.js')
const { assertIsolated, e2eOn } = require('../electron/lib/e2eguard.js')
const { accessView } = await import('../src/lib/accessState.js')
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'iris-sa2-'))
const STALE = 'stale-owner-token-0123456789'

// ------------------------------------------------------------------ SA2-05
test('SA2-05: an OAuth-paired remote device with a stale clear hub_token keeps its grant and onboarded state', () => {
  const d = tmp()
  const p = { configFile: path.join(d, 'config.json') }
  // the real shape: role remote, onboarded, auth oauth, a credential file next to config.json, and the stale token
  fs.writeFileSync(path.join(d, 'oauth-100.64.0.5_7865.bin'), '{"refresh_token":"irt_x"}')
  fs.writeFileSync(p.configFile, JSON.stringify({ schema: 2, role: 'remote', hub_url: 'ws://100.64.0.5:7865/ws', hub_token: STALE, auth: 'oauth', onboarded: true, hub_id: 'h1', hub_key: 'k' }))
  const r = cfg.scrubClearToken(p)
  assert.equal(r.scrubbed, true, 'the one-time notice still shows')
  assert.equal(r.needsPairing, false)
  assert.equal(r.keptPairing, true)
  const after = JSON.parse(fs.readFileSync(p.configFile, 'utf8'))
  assert.equal(after.hub_token, '')
  assert.equal(after.onboarded, true)
  assert.equal(after.auth, 'oauth')
  assert.equal(after.role, 'remote')
  assert.equal(after.hub_id, 'h1')
  assert.equal(after.hub_key, 'k')
  assert.equal(JSON.stringify(after).includes(STALE), false)
  assert.equal(fs.existsSync(path.join(d, 'oauth-100.64.0.5_7865.bin')), true, 'the grant file is untouched')
  assert.equal(cfg.scrubClearToken(p).scrubbed, false, 'second start: nothing left, no second notice')
  // the loaded config is what main.js / ensureOnboarded read: onboarded stays true, so no onboarding window opens
  assert.equal(cfg.loadConfig(p).config.onboarded, true)
  assert.equal(cfg.rendererConfig(cfg.loadConfig(p).config, 'pc', null).auth, 'oauth')
})

test('SA2-05: a paired device whose config lost the auth flag is recognised by its credential file', () => {
  const d = tmp()
  const p = { configFile: path.join(d, 'config.json') }
  fs.writeFileSync(path.join(d, 'oauth-box.tail1234.ts.net_7865.bin'), 'x')
  fs.writeFileSync(p.configFile, JSON.stringify({ schema: 2, role: 'remote', hub_url: 'ws://box.tail1234.ts.net:7865/ws', hub_token: STALE, onboarded: true }))
  const r = cfg.scrubClearToken(p)
  assert.deepEqual({ s: r.scrubbed, n: r.needsPairing }, { s: true, n: false })
  const after = JSON.parse(fs.readFileSync(p.configFile, 'utf8'))
  assert.equal(after.onboarded, true)
  assert.equal(after.auth, 'oauth')
  assert.equal(after.hub_token, '')
})

test('SA2-05: a remote device with ONLY the old token (no oauth auth, no credential file) still has to pair again', () => {
  const d = tmp()
  const p = { configFile: path.join(d, 'config.json') }
  fs.writeFileSync(path.join(d, 'oauth-some-other-hub_7865.bin'), 'x')
  fs.writeFileSync(p.configFile, JSON.stringify({ schema: 2, role: 'remote', hub_url: 'ws://100.64.0.5:7865/ws', hub_token: STALE, onboarded: true }))
  const r = cfg.scrubClearToken(p)
  assert.equal(r.needsPairing, true)
  const after = JSON.parse(fs.readFileSync(p.configFile, 'utf8'))
  assert.equal(after.onboarded, false)
  assert.equal(after.auth, undefined)
})

test('SA2-05: main.js shows the "you stay paired" notice for a kept pairing and shell.js skips onboarding when onboarded', () => {
  const main = fs.readFileSync(new URL('../electron/main.js', import.meta.url), 'utf8')
  assert.match(main, /scrubbed\.keptPairing/)
  assert.match(main, /stays paired/)
  const shell = fs.readFileSync(new URL('../electron/shell.js', import.meta.url), 'utf8')
  assert.match(shell, /if \(appConfig\.onboarded\) return Promise\.resolve\(appConfig\)/)
})

// ------------------------------------------------------------------ SA2-04
test('SA2-04: IRIS_E2E truthy spellings all switch the guard on; only empty/0/false/no/off are off', () => {
  for (const v of ['1', 'true', 'TRUE', 'yes', 'on', ' 1 ', 'anything']) assert.equal(e2eOn({ IRIS_E2E: v }), true, v)
  for (const v of ['', '0', 'false', 'no', 'off', undefined]) assert.equal(e2eOn({ IRIS_E2E: v }), false, String(v))
  const r = assertIsolated({ env: { IRIS_E2E: 'true' }, platform: process.platform, homeDir: '/h' })
  assert.match(r, /must set IRIS_CONFIG_DIR/)
})

test('SA2-04: a junction / symlink into the real IRIS dir is refused', (t) => {
  const d = tmp()
  const home = path.join(d, 'home')
  const roaming = path.join(home, 'AppData', 'Roaming')
  const real = path.join(roaming, 'IRIS')
  fs.mkdirSync(real, { recursive: true })
  fs.mkdirSync(path.join(d, 'ihome'))
  const link = path.join(d, 'innocent')
  try {
    fs.symlinkSync(real, link, 'junction')
  } catch (err) {
    t.skip(`cannot create a link here: ${err.message}`)
    return
  }
  const env = { IRIS_E2E: 'true', IRIS_CONFIG_DIR: link, IRIS_HOME: path.join(d, 'ihome'), APPDATA: roaming, LOCALAPPDATA: path.join(home, 'AppData', 'Local') }
  assert.match(assertIsolated({ env, platform: 'win32', homeDir: home }) || '', /real user IRIS directory/)
  // a not-yet-existing child below the link is refused too, and a genuinely separate temp dir is fine
  const env2 = { ...env, IRIS_CONFIG_DIR: path.join(link, 'new', 'child') }
  assert.match(assertIsolated({ env: env2, platform: 'win32', homeDir: home }) || '', /real user IRIS directory/)
  const ok = { ...env, IRIS_CONFIG_DIR: path.join(d, 'throwaway') }
  assert.equal(assertIsolated({ env: ok, platform: 'win32', homeDir: home }), null)
})

// ------------------------------------------------------------------ SA2-03
function hostRefusedSession() {
  const store = { saved: { refresh_token: 'irt_secret', grant_id: 'g' }, cleared: false, load() { return this.saved }, save(v) { this.saved = v }, clear() { this.cleared = true; this.saved = null } }
  let refuse = true
  const fetch = async () => ({
    status: refuse ? 421 : 200,
    json: async () => (refuse
      ? { error: 'invalid_request', code: 'host_not_allowed', host: 'desk.lan:7865', error_description: "the hub doesn't recognise the address desk.lan:7865; add it to IRIS_ALLOWED_HOSTS" }
      : { access_token: 'at_new', refresh_token: 'irt_rot', expires_in: 900, grant_id: 'g' }),
  })
  const s = new OAuthSession({ hubUrl: 'ws://100.64.0.2:7865/ws', deviceName: 'x', store, fetchImpl: fetch, fetch })
  return { s, store, allow: () => { refuse = false } }
}

test('SA2-03: a 421 host refusal on refresh is a clear, non-revoking error; the credential is kept and recovers', async () => {
  const { s, store, allow } = hostRefusedSession()
  await assert.rejects(() => s._refresh('irt_secret'), (e) => e instanceof OAuthError && e.revoked === false && e.code === 'host_not_allowed' && /IRIS_ALLOWED_HOSTS/.test(e.message))
  assert.equal(store.cleared, false)
  assert.equal(store.saved.refresh_token, 'irt_secret')
  const st = s.status()
  assert.equal(st.lastError.code, 'host_not_allowed')
  assert.match(st.lastError.message, /IRIS_ALLOWED_HOSTS/)
  allow()
  assert.equal(await s._refresh('irt_secret'), 'at_new')
  assert.equal(s.status().lastError, null, 'recovered: the warning clears')
})

test('SA2-03: Settings shows the unrecognised address and what to do, and the device stays paired', () => {
  const v = accessView({ auth: 'oauth', hasToken: false, connected: false, hubUrl: 'ws://desk.lan:7865/ws', authIssue: { code: 'host_not_allowed', message: "the hub doesn't recognise the address desk.lan:7865; add it to IRIS_ALLOWED_HOSTS" } })
  assert.equal(v.tone, 'fail')
  assert.match(v.label, /doesn't recognise the address desk\.lan:7865/)
  assert.match(v.detail, /IRIS_ALLOWED_HOSTS/)
  assert.match(v.detail, /stays paired/)
  assert.match(v.checks.join(' '), /IRIS_ALLOWED_HOSTS/)
  // no issue: the normal views are unchanged
  assert.equal(accessView({ auth: 'oauth', hasToken: false, connected: true, hubUrl: 'ws://desk.lan:7865/ws' }).tone, 'ok')
})
