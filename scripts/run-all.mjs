#!/usr/bin/env node
// `npm run all`: start the hub, wait until it answers, then open the app.
// Ctrl+C stops both. The hub banner (URL, token status, models) is printed by dev-hub.mjs.

import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')

function portFromEnv() {
  if (process.env.HUB_PORT) return process.env.HUB_PORT
  const f = join(root, 'hub', '.env')
  if (existsSync(f)) {
    const m = readFileSync(f, 'utf8').match(/^\s*HUB_PORT\s*=\s*(\d+)/m)
    if (m) return m[1]
  }
  return '7865'
}
const port = portFromEnv()

const children = []
let stopping = false
function stop(code = 0) {
  if (stopping) return
  stopping = true
  for (const c of children) {
    try {
      // On Windows a plain kill() leaves grandchildren (vite/electron) running.
      if (process.platform === 'win32') spawn('taskkill', ['/pid', String(c.pid), '/T', '/F'], { stdio: 'ignore' })
      else c.kill()
    } catch (err) {
      console.warn(`[iris] could not stop a child process: ${err.message}`)
    }
  }
  setTimeout(() => process.exit(code), 500)
}
process.on('SIGINT', () => stop(0))
process.on('SIGTERM', () => stop(0))

const hub = spawn(process.execPath, [join(root, 'scripts', 'dev-hub.mjs')], { cwd: root, stdio: 'inherit' })
children.push(hub)
hub.on('exit', (code) => {
  if (!stopping) console.error(`[iris] hub exited (code ${code ?? 0}); stopping.`)
  stop(code ?? 0)
})

async function hubUp() {
  try {
    return (await fetch(`http://127.0.0.1:${port}/status`, { signal: AbortSignal.timeout(1500) })).ok
  } catch {
    return false
  }
}

const deadline = Date.now() + 180_000
while (!stopping && Date.now() < deadline && !(await hubUp())) await new Promise((r) => setTimeout(r, 750))
if (!stopping) {
  if (!existsSync(join(root, 'clients', 'laptop', 'node_modules'))) {
    console.error('[iris] app dependencies missing. Run: python scripts/setup.py')
    stop(1)
  } else {
    const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm'
    const app = spawn(npm, ['--prefix', 'clients/laptop', 'run', 'dev'], {
      cwd: root,
      stdio: 'inherit',
      shell: process.platform === 'win32',
    })
    children.push(app)
    app.on('exit', (code) => stop(code ?? 0))
  }
}
