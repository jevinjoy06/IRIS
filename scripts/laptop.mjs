#!/usr/bin/env node
// One command for a client machine:  npm run laptop
//   1. makes sure the app's npm dependencies are installed and current
//   2. checks the hub answers (with actionable hints) and accepts this machine's token
//   3. starts the app UI and the device agent together; Ctrl+C stops both
// The hub, Ollama and the models live on the desktop; nothing here needs them.

import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { ensure } from './ensure-deps.mjs'
import { resolvePython } from './py.mjs'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const laptop = join(root, 'clients', 'laptop')

function fail(msg) {
  console.error(`[iris] ${msg}`)
  process.exit(1)
}

// --- config ---------------------------------------------------------------------
const cfgPath = join(laptop, 'config.json')
if (!existsSync(cfgPath)) {
  fail('clients/laptop/config.json is missing. On the desktop run:  python scripts/pair.py\n       then here:  py scripts/setup.py --client-only')
}
let cfg
try {
  cfg = JSON.parse(readFileSync(cfgPath, 'utf8'))
} catch (err) {
  fail(`clients/laptop/config.json is not valid JSON (${err.message}). Re-run: py scripts/setup.py --client-only`)
}

// --- 1. dependencies ------------------------------------------------------------
if (!ensure(laptop)) fail('app dependencies are not ready; fix the error above and re-run: npm run laptop')

// --- 2. hub check ---------------------------------------------------------------
async function checkHub() {
  let u
  try {
    u = new URL(String(cfg.hub_url || ''))
  } catch {
    return fail(`hub_url ${JSON.stringify(cfg.hub_url)} in clients/laptop/config.json is not a valid URL. Re-run: py scripts/setup.py --client-only`)
  }
  const base = `http://${u.host}`
  try {
    const res = await fetch(`${base}/status`, { signal: AbortSignal.timeout(3000) })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
  } catch (err) {
    console.warn(`[iris] cannot reach the hub at ${base} (${err.message}). Starting anyway; the app retries on its own.`)
    console.warn('       Check: is the hub running on the desktop (npm run hub)? Is Tailscale connected on both machines?')
    console.warn(`       Is HUB_HOST in the desktop's hub/.env its Tailscale IP, and does Windows Firewall allow TCP ${u.port || 7865}?`)
    return
  }
  try {
    const res = await fetch(`${base}/api/devices`, {
      headers: { Authorization: `Bearer ${String(cfg.hub_token || '').trim()}` },
      signal: AbortSignal.timeout(3000),
    })
    if (res.status === 401 || res.status === 403) {
      fail('the hub rejected this machine\'s token. Re-pair: run  python scripts/pair.py  on the desktop, then  py scripts/setup.py --client-only  here.')
    }
    console.log(`[iris] hub reachable at ${base}; token accepted`)
  } catch (err) {
    console.warn(`[iris] could not verify the token (${err.message}); continuing.`)
  }
}
await checkHub()

// --- 3. run UI + agent ------------------------------------------------------------
const py = resolvePython(process.env.PYTHON)
if (!py) fail('Python not found (needed for the device agent). Install Python 3.11+ from python.org; on Windows the "py" launcher works too.')

const children = []
let stopping = false

function prefixed(name, stream, sink) {
  let buf = ''
  stream.on('data', (chunk) => {
    buf += chunk.toString()
    const lines = buf.split(/\r?\n/)
    buf = lines.pop() ?? ''
    for (const l of lines) sink.write(`[${name}] ${l}\n`)
  })
  stream.on('end', () => {
    if (buf) sink.write(`[${name}] ${buf}\n`)
  })
}

function launch(name, cmd, args, opts = {}) {
  const child = spawn(cmd, args, { cwd: root, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true, ...opts })
  prefixed(name, child.stdout, process.stdout)
  prefixed(name, child.stderr, process.stderr)
  child.on('error', (err) => {
    console.error(`[iris] could not start ${name}: ${err.message}`)
    stop(1)
  })
  child.on('exit', (code) => {
    if (!stopping) console.error(`[iris] ${name} exited (code ${code ?? 0}); stopping.`)
    stop(code ?? 0)
  })
  children.push(child)
}

function stop(code) {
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

console.log('[iris] starting the app and the device agent (Ctrl+C stops both)')
launch('agent', py.cmd, [...py.pre, '-u', join('clients', 'laptop', 'agent.py')])
const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm'
launch('app', npm, ['--prefix', 'clients/laptop', 'run', 'dev'], { shell: process.platform === 'win32' })
