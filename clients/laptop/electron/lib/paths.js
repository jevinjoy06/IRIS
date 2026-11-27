// Path resolution: dev (source tree) vs packaged (installed app).
// Pure function of its inputs so it is unit-testable without Electron.
const path = require('path')
const os = require('os')

function resolvePaths({
  platform = process.platform,
  env = process.env,
  isPackaged = false,
  resourcesPath = '',
  appPath = '',
  homeDir = os.homedir(),
} = {}) {
  const win = platform === 'win32'
  const j = win ? path.win32.join : path.posix.join
  const roaming = env.APPDATA || j(homeDir, 'AppData', 'Roaming')
  const local = env.LOCALAPPDATA || j(homeDir, 'AppData', 'Local')

  // IRIS_CONFIG_DIR / IRIS_HOME exist for tests and portable installs; users never need them.
  const configDir =
    env.IRIS_CONFIG_DIR ||
    (win ? j(roaming, 'IRIS') : j(env.XDG_CONFIG_HOME || j(homeDir, '.config'), 'iris'))
  const dataDir =
    env.IRIS_HOME || (win ? j(local, 'IRIS') : j(env.XDG_DATA_HOME || j(homeDir, '.local', 'share'), 'iris'))

  // Packaged: the hub + packaging scripts are shipped as extraResources/hub-bundle.
  // Dev: the repo root (clients/laptop/../..).
  const hubBundle = isPackaged ? j(resourcesPath, 'hub-bundle') : path.resolve(appPath, '..', '..')

  return {
    mode: isPackaged ? 'packaged' : 'dev',
    // true when IRIS_CONFIG_DIR points the app at a throwaway dir (tests, portable installs): nothing here is the user's real config
    isolated: Boolean(env.IRIS_CONFIG_DIR),
    // SA-AUTH-07: the in-tree legacy config is only migrated into a REAL user config when asked for explicitly
    allowLegacyMigration: env.IRIS_MIGRATE_LEGACY_CONFIG === '1',
    configDir,
    configFile: j(configDir, 'config.json'),
    dataDir,
    runtimeDir: j(dataDir, 'runtime'),
    logDir: j(dataDir, 'logs'),
    hubBundle,
    hubctl: j(hubBundle, 'packaging', 'hubctl.py'),
    requirementsLock: j(hubBundle, 'hub', 'requirements.lock.txt'),
    // Pre-installer location of the config (read once for migration, never written).
    legacyConfig: isPackaged ? null : j(appPath, 'config.json'),
    distIndex: j(appPath, 'dist', 'index.html'),
  }
}

module.exports = { resolvePaths }
