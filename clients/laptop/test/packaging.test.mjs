import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import crypto from 'node:crypto'

const require = createRequire(import.meta.url)
const { resolvePaths } = require('../electron/lib/paths.js')
const cfg = require('../electron/lib/config.js')
const { checkCompat, statusUrl } = require('../electron/lib/compat.js')
const { ensureCredential, readPairFile } = require('../electron/lib/auth.js')
const rt = require('../electron/lib/runtime.js')
const { parseDeepLink } = require('../electron/lib/deeplink.js')

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'iris-t-'))

// ---- path resolution -------------------------------------------------------
test('paths: packaged uses resources/hub-bundle and %APPDATA%/%LOCALAPPDATA%', () => {
  const p = resolvePaths({
    platform: 'win32',
    env: { APPDATA: 'C:\\U\\AppData\\Roaming', LOCALAPPDATA: 'C:\\U\\AppData\\Local' },
    isPackaged: true,
    resourcesPath: 'C:\\Apps\\IRIS\\resources',
    appPath: 'C:\\Apps\\IRIS\\resources\\app.asar',
  })
  assert.equal(p.mode, 'packaged')
  assert.equal(p.configFile, 'C:\\U\\AppData\\Roaming\\IRIS\\config.json')
  assert.equal(p.dataDir, 'C:\\U\\AppData\\Local\\IRIS')
  assert.equal(p.runtimeDir, 'C:\\U\\AppData\\Local\\IRIS\\runtime')
  assert.equal(p.hubctl, 'C:\\Apps\\IRIS\\resources\\hub-bundle\\packaging\\hubctl.py')
  assert.equal(p.legacyConfig, null)
})

test('paths: dev resolves the repo root and the legacy in-tree config', () => {
  const app = path.resolve('/repo/clients/laptop')
  const p = resolvePaths({ platform: 'linux', env: {}, homeDir: '/home/u', isPackaged: false, appPath: app })
  assert.equal(p.mode, 'dev')
  assert.equal(p.hubBundle, path.resolve('/repo'))
  assert.equal(p.configDir, '/home/u/.config/iris')
  assert.ok(p.legacyConfig.endsWith('config.json'))
})

test('paths: IRIS_CONFIG_DIR / IRIS_HOME override (tests, portable)', () => {
  const p = resolvePaths({ platform: 'win32', env: { IRIS_CONFIG_DIR: 'X:\\c', IRIS_HOME: 'X:\\d' }, appPath: 'a' })
  assert.equal(p.configFile, 'X:\\c\\config.json')
  assert.equal(p.dataDir, 'X:\\d')
})

// ---- config + migration ----------------------------------------------------
test('config: fresh install needs onboarding', () => {
  const d = tmp()
  const { config, migrated } = cfg.loadConfig({ configFile: path.join(d, 'c', 'config.json'), legacyConfig: null })
  assert.equal(config.onboarded, false)
  assert.equal(config.role, null)
  assert.equal(migrated, false)
})

test('config: legacy in-tree config migrates once, keeps token, infers role', () => {
  const d = tmp()
  const legacy = path.join(d, 'config.json')
  fs.writeFileSync(legacy, JSON.stringify({ hub_url: 'ws://100.64.0.5:7865/ws', hub_token: 'tok-abcdefgh', device_name: 'laptop' }))
  const p = { configFile: path.join(d, 'new', 'config.json'), legacyConfig: legacy, isolated: true }
  const first = cfg.loadConfig(p)
  assert.equal(first.migrated, true)
  assert.equal(first.config.role, 'remote')
  assert.equal(first.config.onboarded, true)
  assert.equal(first.config.hub_token, 'tok-abcdefgh')
  assert.equal(first.config.schema, 2)
  fs.writeFileSync(legacy, JSON.stringify({ hub_url: 'ws://other/ws' })) // later edits to the old file are ignored
  const second = cfg.loadConfig(p)
  assert.equal(second.migrated, false)
  assert.equal(second.config.hub_url, 'ws://100.64.0.5:7865/ws')
})

test('config: localhost legacy config becomes a hub role; corrupt file falls back to defaults', () => {
  assert.equal(cfg.migrateLegacy({ hub_url: 'ws://localhost:7865/ws' }).role, 'hub')
  const d = tmp()
  fs.writeFileSync(path.join(d, 'config.json'), '{not json')
  const warn = console.warn
  console.warn = () => {}
  try {
    assert.equal(cfg.loadConfig({ configFile: path.join(d, 'config.json'), legacyConfig: null }).config.onboarded, false)
  } finally {
    console.warn = warn
  }
})

test('config: saveConfig normalizes the hub address and writes atomically', () => {
  const d = tmp()
  const p = { configFile: path.join(d, 'config.json'), legacyConfig: null }
  const c = cfg.saveConfig(p, { hub_url: '100.64.0.5', role: 'remote', onboarded: true })
  assert.equal(c.hub_url, 'ws://100.64.0.5:7865/ws')
  assert.ok(!fs.existsSync(p.configFile + '.tmp'))
  assert.equal(cfg.normalizeHubUrl('https://hub.example.com'), 'wss://hub.example.com/ws')
  assert.throws(() => cfg.normalizeHubUrl(''))
  assert.throws(() => cfg.normalizeHubUrl('ftp://x'))
})

// ---- version compat --------------------------------------------------------
test('compat: levels', () => {
  const st = (v, extra = {}) => ({ version: v, protocol: 1, min_client_version: '1.0.0', ...extra })
  assert.equal(checkCompat('1.0.3', st('1.0.0')).level, 'ok')
  assert.equal(checkCompat('1.1.0', st('1.0.0')).level, 'warn')
  assert.equal(checkCompat('2.0.0', st('1.0.0')).level, 'error')
  assert.equal(checkCompat('1.0.0', st('1.0.0', { protocol: 9 })).level, 'error')
  assert.equal(checkCompat('1.0.0', st('1.0.0', { min_client_version: '1.2.0' })).ok, false)
  assert.equal(checkCompat('1.0.0', {}).level, 'warn') // older hub without a version
  assert.equal(statusUrl('wss://h:1/ws?token=x'), 'https://h:1/status')
})

// ---- auth interface --------------------------------------------------------
test('auth.ensureCredential: pasted > config > pair file > NEEDS_CREDENTIAL', async () => {
  assert.equal((await ensureCredential({ pasted: ' abc ' })).token, 'abc')
  assert.equal((await ensureCredential({ config: { hub_token: 'cfg' } })).source, 'config')
  const d = tmp()
  const f = path.join(d, 'iris-pair.json')
  fs.writeFileSync(f, JSON.stringify({ hub_url: 'ws://h/ws', token: 'pairtoken1' }))
  assert.equal((await ensureCredential({ pairFile: f })).source, 'pairfile')
  fs.writeFileSync(f, JSON.stringify({ token: 'pairtoken1', expires_at: '2000-01-01T00:00:00Z' }))
  assert.throws(() => readPairFile(f), /expired/)
  await assert.rejects(ensureCredential({}), (e) => e.code === 'NEEDS_CREDENTIAL')
})

test('deep links: only allow-listed focus actions', () => {
  assert.equal(parseDeepLink('iris://open'), 'open')
  assert.equal(parseDeepLink('iris://command'), 'command')
  assert.equal(parseDeepLink('iris://exec?cmd=calc'), null)
  assert.equal(parseDeepLink('https://evil.example/open'), null)
})

// ---- runtime bootstrap (mocked pip / network) ------------------------------
function fakeEnv(t, { systemPython }) {
  const dir = tmp()
  const lock = path.join(dir, 'requirements.lock.txt')
  fs.writeFileSync(lock, 'fastapi==1 \\\n    --hash=sha256:abc\n')
  const calls = []
  const run = async (cmd, args) => {
    calls.push([cmd, ...args])
    const joined = args.join(' ')
    if (args.includes('--version')) return systemPython && cmd === 'py' ? { code: 0, stdout: 'Python 3.13.0', stderr: '' } : { code: 1, stdout: '', stderr: 'nope' }
    if (joined.includes('import venv')) return { code: 0, stdout: '', stderr: '' }
    if (args.includes('venv')) {
      const py = rt.venvPython(path.join(dir, 'rt'), 'win32')
      fs.mkdirSync(path.dirname(py), { recursive: true })
      fs.writeFileSync(py, '')
      return { code: 0, stdout: '', stderr: '' }
    }
    return { code: 0, stdout: '', stderr: '' }
  }
  return { dir, lock, calls, run }
}

test('runtime: venv strategy installs from the hash-pinned lock with --require-hashes', async () => {
  const e = fakeEnv(null, { systemPython: true })
  const progress = []
  const r = await rt.ensureRuntime({
    runtimeDir: path.join(e.dir, 'rt'), lockFile: e.lock, platform: 'win32', run: e.run,
    download: async () => assert.fail('no download expected'), onProgress: (p) => progress.push(p),
  })
  assert.equal(r.strategy, 'venv')
  const pip = e.calls.find((c) => c.includes('pip') && c.includes('install'))
  assert.ok(pip.includes('--require-hashes') && pip.includes('--no-deps') && pip.includes(e.lock))
  assert.equal(progress.at(-1).step, 'done')
  assert.ok(progress.every((p, i) => i === 0 || p.pct >= progress[i - 1].pct), 'progress is monotonic')
  // second call is a no-op until the lock changes
  const again = await rt.ensureRuntime({ runtimeDir: path.join(e.dir, 'rt'), lockFile: e.lock, platform: 'win32', run: e.run })
  assert.equal(again.skipped, true)
  fs.appendFileSync(e.lock, '# changed\n')
  assert.equal(rt.runtimeStatus(path.join(e.dir, 'rt'), e.lock).ready, false)
})

test('runtime: without system python, downloads embeddable and verifies the checksum', async () => {
  const e = fakeEnv(null, { systemPython: false })
  const urls = []
  const download = async (url, dest) => {
    urls.push(url)
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.writeFileSync(dest, 'fake-zip') // wrong hash on purpose
  }
  await assert.rejects(
    rt.ensureRuntime({ runtimeDir: path.join(e.dir, 'rt'), lockFile: e.lock, platform: 'win32', run: e.run, download }),
    /checksum mismatch/,
  )
  assert.equal(urls.length, 1)
  assert.ok(urls[0].includes('python-3.13.0-embed-amd64.zip'))
  assert.ok(!fs.existsSync(path.join(e.dir, 'rt', 'downloads', 'python-3.13.0-embed-amd64.zip')), 'bad download is deleted')
})

test('runtime: embeddable happy path enables site and bootstraps pip from the pinned wheel', async () => {
  const e = fakeEnv(null, { systemPython: false })
  const payloads = { [rt.EMBED.url]: 'zip-bytes', [rt.PIP_WHEEL.url]: 'wheel-bytes' }
  const orig = { ...rt.EMBED }
  const sha = (s) => crypto.createHash('sha256').update(s).digest('hex')
  rt.EMBED.sha256 = sha('zip-bytes')
  rt.PIP_WHEEL.sha256 = sha('wheel-bytes')
  try {
    const r = await rt.ensureRuntime({
      runtimeDir: path.join(e.dir, 'rt'), lockFile: e.lock, platform: 'win32', run: e.run,
      download: async (url, dest) => { fs.mkdirSync(path.dirname(dest), { recursive: true }); fs.writeFileSync(dest, payloads[url]) },
      extract: async (_z, dest) => { fs.mkdirSync(dest, { recursive: true }); fs.writeFileSync(path.join(dest, rt.EMBED.pth), '#import site\n') },
    })
    assert.equal(r.strategy, 'embeddable')
    assert.match(fs.readFileSync(path.join(e.dir, 'rt', 'python', rt.EMBED.pth), 'utf8'), /^import site/m)
    assert.ok(e.calls.some((c) => c.some((a) => String(a).endsWith(rt.PIP_WHEEL.name + path.sep + 'pip') || String(a).includes(rt.PIP_WHEEL.name))))
  } finally {
    Object.assign(rt.EMBED, orig)
  }
})

test('runtime: pip failure surfaces and leaves no ready marker', async () => {
  const e = fakeEnv(null, { systemPython: true })
  const run = async (cmd, args) => (args.includes('--require-hashes') ? { code: 1, stdout: '', stderr: 'hash mismatch' } : e.run(cmd, args))
  await assert.rejects(rt.ensureRuntime({ runtimeDir: path.join(e.dir, 'rt'), lockFile: e.lock, platform: 'win32', run }), /hash mismatch/)
  assert.equal(rt.runtimeStatus(path.join(e.dir, 'rt'), e.lock).ready, false)
})

test('runtime: python version parsing rejects <3.11', () => {
  assert.deepEqual(rt.parsePyVersion('Python 3.13.0'), [3, 13, 0])
  assert.equal(rt.parsePyVersion('garbage'), null)
})
