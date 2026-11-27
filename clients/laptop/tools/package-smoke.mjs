// Smoke test for a built (unpacked or installed) IRIS app, using a throwaway profile:
//   node tools/package-smoke.mjs [path/to/IRIS.exe]
// Starts a stub hub, launches the app with IRIS_SMOKE=1 (hidden window loads the real UI, queries
// the stub's /status for version compat, writes a JSON report, exits) and checks the report.
// Touches nothing outside a temp dir: IRIS_CONFIG_DIR / IRIS_HOME point there, port is ephemeral.
import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { existsSync, mkdtempSync, readFileSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const exe = resolve(process.argv[2] || join(here, '..', '..', '..', 'dist', 'installer', 'win-unpacked', 'IRIS.exe'))
if (!existsSync(exe)) {
  console.error(`app not found: ${exe} (run npm run package:dir first)`)
  process.exit(2)
}

const hubVersion = JSON.parse(readFileSync(join(here, '..', 'package.json'), 'utf8')).version
const stub = createServer((req, res) => {
  if (req.url === '/status') {
    res.setHeader('content-type', 'application/json')
    res.end(JSON.stringify({ version: hubVersion, protocol: 1, min_client_version: '1.0.0', connected_clients: 0 }))
  } else {
    res.statusCode = 404
    res.end()
  }
})
await new Promise((r) => stub.listen(0, '127.0.0.1', r))
const port = stub.address().port

const tmp = mkdtempSync(join(tmpdir(), 'iris-smoke-'))
const cfgDir = join(tmp, 'config')
const out = join(tmp, 'report.json')
const { mkdirSync } = await import('node:fs')
mkdirSync(cfgDir, { recursive: true })
writeFileSync(join(cfgDir, 'config.json'), JSON.stringify({ schema: 2, onboarded: true, role: 'remote', hub_url: `ws://127.0.0.1:${port}/ws` }))

const child = spawn(exe, ['--smoke'], {
  env: { ...process.env, IRIS_SMOKE: '1', IRIS_SMOKE_OUT: out, IRIS_CONFIG_DIR: cfgDir, IRIS_HOME: join(tmp, 'data'), ELECTRON_ENABLE_LOGGING: '0' },
  stdio: 'ignore',
  windowsHide: true,
})
const killer = setTimeout(() => child.kill(), 60000)
const code = await new Promise((r) => child.on('exit', r))
clearTimeout(killer)
stub.close()

let report = null
try {
  report = JSON.parse(readFileSync(out, 'utf8'))
} catch {
  /* reported below */
}
rmSync(tmp, { recursive: true, force: true })
console.log(JSON.stringify({ exitCode: code, report }, null, 2))
const ok = code === 0 && report?.ok && report.compat?.level === 'ok' && report.rendererConfig?.hubUrl?.includes(String(port))
console.log(ok ? 'SMOKE PASS' : 'SMOKE FAIL')
process.exit(ok ? 0 : 1)
