// Client config at <configDir>/config.json (%APPDATA%/IRIS on Windows).
// v2 schema, migrated from the legacy in-tree clients/laptop/config.json.
const fs = require('fs')
const path = require('path')

const SCHEMA_VERSION = 2
const DEFAULT_URL = 'ws://localhost:7865/ws'

const DEFAULTS = Object.freeze({
  schema: SCHEMA_VERSION,
  role: null, // 'hub' (this PC runs the hub) | 'remote' (connect to my hub) | null = needs onboarding
  hub_url: DEFAULT_URL,
  hub_token: '',
  device_name: null,
  start_at_login: false,
  auto_update: true,
  onboarded: false,
})

function isLocalUrl(u) {
  try {
    const h = new URL(u).hostname
    return ['localhost', '127.0.0.1', '::1', '[::1]'].includes(h)
  } catch {
    return false
  }
}

// Accepts "host", "host:port", "http(s)://host[:port]", "ws(s)://host[:port][/ws]" -> ws(s)://host:port/ws
function normalizeHubUrl(input) {
  let s = String(input || '').trim()
  if (!s) throw new Error('Enter your hub address, e.g. 100.64.0.5:7865')
  if (!/^[a-z]+:\/\//i.test(s)) s = 'ws://' + s
  s = s.replace(/^http:/i, 'ws:').replace(/^https:/i, 'wss:')
  let u
  try {
    u = new URL(s)
  } catch {
    throw new Error('That does not look like a valid address')
  }
  if (u.protocol !== 'ws:' && u.protocol !== 'wss:') throw new Error('Use a ws:// or wss:// address')
  if (!u.port && u.protocol === 'ws:') u.port = '7865'
  if (!u.pathname || u.pathname === '/') u.pathname = '/ws'
  u.search = ''
  u.hash = ''
  return u.toString()
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'))
  } catch (err) {
    if (err.code !== 'ENOENT') console.warn('[iris] config unreadable:', file, err.message)
    return null
  }
}

// Atomic write (temp + rename) so a crash never leaves a half-written config.
function writeJson(file, data) {
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const tmp = file + '.tmp'
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2), { mode: 0o600 })
  fs.renameSync(tmp, file)
}

function migrateLegacy(legacy) {
  const url = legacy.hub_url || DEFAULT_URL
  return {
    ...DEFAULTS,
    ...legacy,
    schema: SCHEMA_VERSION,
    hub_url: url,
    role: isLocalUrl(url) ? 'hub' : 'remote',
    onboarded: true, // existing users already configured it by hand
  }
}

// SA-AUTH-07: may the legacy in-tree clients/laptop/config.json be copied into THIS config file? Not when it sits inside the repo
// tree (a dev checkout, an e2e run's test config with 127.0.0.1:7899 and a test token) and the target is the user's real config,
// unless the user passed --migrate-legacy-config / IRIS_MIGRATE_LEGACY_CONFIG=1. An isolated config dir (IRIS_CONFIG_DIR) is a
// throwaway and may be seeded from it.
function legacyMigrationAllowed(p) {
  if (!p.legacyConfig) return false
  if (p.isolated || p.allowLegacyMigration) return true
  return false
}

// From source: `python scripts/setup.py` marks the checkout with .iris-role. On a hub checkout the installer's first-run
// wizard is wrong (it would set up a second runtime and a second hub), so with no config of its own the app talks to the hub
// on this PC and signs in with the loopback local-owner grant. Only the role and HUB_PORT are read from the source tree: no
// address and no token (SA-AUTH-07 stays: nothing is migrated). Not applied to isolated (IRIS_CONFIG_DIR) runs.
function sourceHubDefaults(p, env = process.env) {
  if (p.mode !== 'dev' || p.isolated || !p.hubBundle) return null
  const read = (...parts) => {
    try {
      return fs.readFileSync(path.join(p.hubBundle, ...parts), 'utf8')
    } catch {
      return '' // not set up yet: the wizard shows, as before
    }
  }
  if (read('.iris-role').trim() !== 'hub') return null
  const fromFile = read('hub', '.env').match(/^\s*HUB_PORT\s*=\s*["']?(\d+)/m)
  const port = String(env.HUB_PORT || (fromFile && fromFile[1]) || '').trim()
  return { ...DEFAULTS, role: 'hub', onboarded: true, hub_url: /^\d+$/.test(port) ? `ws://localhost:${port}/ws` : DEFAULT_URL }
}

// Returns { config, migrated, legacyRefused }. Only writes when a legacy migration happened.
function loadConfig(p) {
  const existing = readJson(p.configFile)
  if (existing) {
    const merged = { ...DEFAULTS, ...existing }
    if (!merged.schema || merged.schema < SCHEMA_VERSION) merged.schema = SCHEMA_VERSION
    return { config: merged, migrated: false }
  }
  const legacy = p.legacyConfig && fs.existsSync(p.legacyConfig) ? readJson(p.legacyConfig) : null
  if (legacy && !legacyMigrationAllowed(p)) {
    const source = sourceHubDefaults(p)
    if (source) console.log(`[iris] source checkout set up as the hub: connecting to ${source.hub_url} on this PC`)
    else console.warn(`[iris] not migrating ${p.legacyConfig} into ${p.configFile}: it is inside the source tree (pass --migrate-legacy-config to do it on purpose)`)
    return { config: source || { ...DEFAULTS }, migrated: false, legacyRefused: true }
  }
  if (legacy) {
    const config = migrateLegacy(legacy)
    writeJson(p.configFile, config)
    return { config, migrated: true }
  }
  return { config: sourceHubDefaults(p) || { ...DEFAULTS }, migrated: false }
}

// SA-AUTH-05 migration: an owner token must never sit in clear in config.json (%APPDATA% is roaming, synced and backed up). If
// the file still holds one, drop it once and say so: the hub PC's own app uses the loopback local-owner grant, any other device
// pairs with a code. Returns { scrubbed, role, needsPairing } (scrubbed false = nothing to do). Per-profile tokens (dev
// staging/production switching) are left alone and listed in docs/AUTH.md.
// SA2-05: a remote device that is ALREADY paired (auth 'oauth', or an oauth-<host>.bin credential next to config.json for its
// hub_url) only carries a stale clear token: drop the token, keep onboarded/auth/role and the grant, still show the notice.
function isPairedViaOAuth(p, existing) {
  if (existing.auth === 'oauth') return true
  try {
    let host = 'hub'
    try {
      host = new URL(existing.hub_url || '').host.replace(/[^A-Za-z0-9.-]/g, '_')
    } catch {
      /* default name, as oauth_store.js */
    }
    return fs.existsSync(path.join(path.dirname(p.configFile), `oauth-${host}.bin`))
  } catch {
    return false
  }
}

function scrubClearToken(p, { keep = false } = {}) {
  if (keep) return { scrubbed: false }
  const existing = readJson(p.configFile)
  if (!existing || typeof existing.hub_token !== 'string' || !existing.hub_token.trim()) return { scrubbed: false }
  const local = isLocalUrl(existing.hub_url || DEFAULT_URL)
  const next = { ...existing, hub_token: '', legacy_token_scrubbed: new Date().toISOString() }
  const paired = isPairedViaOAuth(p, existing)
  // a remote device that only had the shared token must pair again; an already-paired one keeps its grant; the hub PC itself
  // carries on with its local grant
  const needsPairing = !local && !paired
  if (needsPairing) {
    next.onboarded = false
    delete next.auth
  } else if (!local && paired) {
    next.auth = 'oauth'
  } else if (existing.role !== 'hub') {
    next.role = 'hub'
  }
  writeJson(p.configFile, next)
  return { scrubbed: true, role: next.role || null, needsPairing, keptPairing: !local && paired }
}

function saveConfig(p, patch) {
  const { config } = loadConfig(p)
  const next = { ...config, ...patch, schema: SCHEMA_VERSION }
  if (patch.hub_url !== undefined) next.hub_url = normalizeHubUrl(patch.hub_url)
  writeJson(p.configFile, next)
  return next
}

// Profiles: config.profiles = { production: {hub_url, hub_token}, staging: {...} }. The active one is
// `--profile=NAME` / IRIS_PROFILE / config.profile; its hub_url + hub_token override the top-level ones.
// A name with no matching profile is ignored (never silently falls onto a different hub's token).
function profileFromArgv(argv = [], env = {}) {
  const arg = (argv || []).find((a) => typeof a === 'string' && a.startsWith('--profile='))
  return (arg ? arg.slice('--profile='.length) : env.IRIS_PROFILE || '').trim() || null
}

function resolveProfile(config, requested) {
  const name = requested || config.profile || null
  const prof = name && config.profiles && typeof config.profiles === 'object' ? config.profiles[name] : null
  if (!prof || typeof prof !== 'object') return { name: null, hub_url: config.hub_url, hub_token: config.hub_token }
  return {
    name,
    hub_url: prof.hub_url ? normalizeHubUrl(prof.hub_url) : config.hub_url,
    hub_token: typeof prof.hub_token === 'string' ? prof.hub_token : config.hub_token,
  }
}

// The legacy shared token, for the main process only (served to the page on demand, never in irisConfig).
function rawHubToken(config, profile = null) {
  return resolveProfile(config, profile).hub_token || ''
}

// What the renderer's window.irisConfig sees (same shape as before).
function rendererConfig(config, hostname, profile = null) {
  const prof = resolveProfile(config, profile)
  return {
    hubUrl: prof.hub_url || DEFAULT_URL,
    hasToken: Boolean(prof.hub_token), // the token itself stays in the main process
    // R3-09 endpoint ladder (optional; absent = legacy hub_url only)
    hubUrls: Array.isArray(config.hub_urls) && config.hub_urls.length ? config.hub_urls.map(String) : null,
    hubId: config.hub_id || null,
    allowLan: Boolean(config.allow_lan),
    lanSubnets: Array.isArray(config.lan_subnets) ? config.lan_subnets.map(String) : [],
    profile: prof.name,
    hostname,
    deviceName: config.device_name || null,
    role: config.role,
    auth: config.auth || null, // 'oauth' = paired via the device-code flow
  }
}

module.exports = {
  DEFAULTS,
  SCHEMA_VERSION,
  isLocalUrl,
  normalizeHubUrl,
  loadConfig,
  sourceHubDefaults,
  saveConfig,
  scrubClearToken,
  legacyMigrationAllowed,
  migrateLegacy,
  rendererConfig,
  rawHubToken,
  resolveProfile,
  profileFromArgv,
  readJson,
  writeJson,
}
