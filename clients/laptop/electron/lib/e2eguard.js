// SA-AUTH-07: an e2e run must never read or write the user's real client config / hub data.
// assertIsolated({env, platform, homeDir}) -> null when IRIS_CONFIG_DIR and IRIS_HOME point at throwaway dirs, else a sentence
// saying why not. Pure (no Electron) so test/e2e_guard.test.mjs can exercise it.
const path = require('path')
const os = require('os')
const fs = require('fs')

function realDirs({ platform = process.platform, env = process.env, homeDir = os.homedir() } = {}) {
  const win = platform === 'win32'
  const j = win ? path.win32.join : path.posix.join
  const roaming = env.APPDATA_REAL || env.APPDATA || j(homeDir, 'AppData', 'Roaming')
  const local = env.LOCALAPPDATA_REAL || env.LOCALAPPDATA || j(homeDir, 'AppData', 'Local')
  return win
    ? [j(roaming, 'IRIS'), j(local, 'IRIS'), j(homeDir, 'AppData', 'Roaming', 'IRIS'), j(homeDir, 'AppData', 'Local', 'IRIS')]
    : [j(env.XDG_CONFIG_HOME || j(homeDir, '.config'), 'iris'), j(env.XDG_DATA_HOME || j(homeDir, '.local', 'share'), 'iris')]
}

// SA2-04: a junction / symlink / 8.3 name into the real IRIS dir must not pass. Resolve the longest existing prefix with the
// native realpath (it also expands 8.3 names) and re-append the rest. Falls back to the lexical path when nothing resolves.
function real(p) {
  let cur = path.resolve(p)
  const rest = []
  for (;;) {
    try {
      return path.join(fs.realpathSync.native(cur), ...rest.reverse())
    } catch {
      const up = path.dirname(cur)
      if (up === cur) return path.resolve(p)
      rest.push(path.basename(cur))
      cur = up
    }
  }
}

const norm = (p, platform) => (platform === 'win32' ? path.win32.resolve(real(p)).toLowerCase() : path.posix.resolve(real(p)))

// Any non-empty IRIS_E2E other than an explicit off value turns the guard on, in step with scripts/ and e2e/electron_smoke.py
// ('1', 'true', 'yes', 'on', anything). Only '', '0', 'false', 'no', 'off' are off.
function e2eOn(env = process.env) {
  const v = String(env.IRIS_E2E == null ? '' : env.IRIS_E2E).trim().toLowerCase()
  return v !== '' && !['0', 'false', 'no', 'off'].includes(v)
}

function assertIsolated({ env = process.env, platform = process.platform, homeDir = os.homedir() } = {}) {
  if (!e2eOn(env)) return null
  if (!env.IRIS_CONFIG_DIR || !env.IRIS_HOME) return 'an e2e run (IRIS_E2E=1) must set IRIS_CONFIG_DIR and IRIS_HOME to temporary directories'
  const realD = realDirs({ platform, env, homeDir }).map((d) => norm(d, platform))
  for (const [name, value] of [['IRIS_CONFIG_DIR', env.IRIS_CONFIG_DIR], ['IRIS_HOME', env.IRIS_HOME]]) {
    const n = norm(value, platform)
    if (realD.some((r) => n === r || n.startsWith(r + (platform === 'win32' ? '\\' : '/')))) return `${name} (${value}) is the real user IRIS directory; an e2e run must use a temporary one`
  }
  return null
}

module.exports = { assertIsolated, realDirs, e2eOn }
