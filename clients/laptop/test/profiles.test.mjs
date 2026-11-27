import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { summarize } from '../src/lib/status.js'

const require = createRequire(import.meta.url)
const cfg = require('../electron/lib/config.js')

const base = {
  ...cfg.DEFAULTS,
  hub_url: 'ws://localhost:7865/ws',
  hub_token: 'prod-token',
  profiles: {
    production: { hub_url: 'ws://localhost:7865/ws', hub_token: 'prod-token' },
    staging: { hub_url: 'localhost:7866', hub_token: 'stage-token' },
  },
}

test('profileFromArgv prefers --profile over IRIS_PROFILE', () => {
  assert.equal(cfg.profileFromArgv(['x', '--profile=staging'], { IRIS_PROFILE: 'production' }), 'staging')
  assert.equal(cfg.profileFromArgv(['x'], { IRIS_PROFILE: 'production' }), 'production')
  assert.equal(cfg.profileFromArgv([], {}), null)
})

test('staging profile switches hub_url and token (normalized)', () => {
  const r = cfg.rendererConfig(base, 'pc', 'staging')
  assert.equal(r.hubUrl, 'ws://localhost:7866/ws')
  assert.equal(cfg.rawHubToken(base, 'staging'), 'stage-token')
  assert.equal(r.profile, 'staging')
})

test('no or unknown profile keeps top-level hub and token (never another profile token)', () => {
  const none = cfg.rendererConfig(base, 'pc')
  assert.equal(cfg.rawHubToken(base), 'prod-token')
  assert.equal(none.profile, null)
  const bad = cfg.rendererConfig(base, 'pc', 'nope')
  assert.equal(bad.hubUrl, base.hub_url)
  assert.equal(cfg.rawHubToken(base, 'nope'), 'prod-token')
})

test('config.profile is the default active profile', () => {
  assert.equal(cfg.rawHubToken({ ...base, profile: 'staging' }), 'stage-token')
})

test('summarize carries the hub env so the strip can show STAGING', () => {
  const s = summarize({ connected: true, status: { env: 'staging', ollama: { status: 'ok' } }, devices: [], unread: 0 })
  assert.equal(s.env, 'staging')
  assert.equal(summarize({ connected: true, status: {}, devices: [], unread: 0 }).env, '')
})
