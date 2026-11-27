// Thin wrapper the tray menu uses to drive packaging/hubctl.py with the managed runtime.
const { execFile } = require('child_process')
const fs = require('fs')
const { venvPython, embedPython } = require('./runtime')

function pickPython(p, platform = process.platform, exists = fs.existsSync) {
  for (const c of [venvPython(p.runtimeDir, platform), embedPython(p.runtimeDir, platform)]) if (exists(c)) return c
  return null
}

function runHubctl(p, args, { python = pickPython(p), exec = execFile, timeoutMs = 90000 } = {}) {
  return new Promise((resolve, reject) => {
    if (!python) return reject(new Error('Hub runtime is not installed yet'))
    const env = { ...process.env, IRIS_HOME: p.dataDir, IRIS_ENV: 'production', PYTHONUTF8: '1' }
    exec(python, [p.hubctl, ...args], { env, windowsHide: true, timeout: timeoutMs }, (err, stdout, stderr) => {
      if (err) return reject(new Error((stderr || err.message || '').toString().trim()))
      try {
        resolve(JSON.parse(String(stdout)))
      } catch {
        resolve({ raw: String(stdout) })
      }
    })
  })
}

const hub = (p, opts) => ({
  status: () => runHubctl(p, ['status', '--json'], opts),
  start: () => runHubctl(p, ['start', '--json'], opts),
  stop: () => runHubctl(p, ['stop', '--json'], opts),
  restart: () => runHubctl(p, ['restart', '--json'], opts),
})

module.exports = { pickPython, runHubctl, hub }
