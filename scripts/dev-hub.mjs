#!/usr/bin/env node
// Starts everything the IRIS hub needs: Ollama -> model preload -> hub server.
// Usage: npm run dev   (from the repo root)

import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { connect } from 'node:net'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { resolvePython } from './py.mjs'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')

// --- Read hub/.env (same file the hub itself loads) -------------------------
function loadEnvFile(path) {
  const out = {}
  if (!existsSync(path)) return out
  for (const line of readFileSync(path, 'utf8').split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/)
    if (!m || line.trim().startsWith('#')) continue
    out[m[1]] = m[2].replace(/^(['"])(.*)\1$/, '$2')
  }
  return out
}

const envPath = join(root, 'hub', '.env')
if (!existsSync(envPath)) {
  console.warn('[iris] hub/.env not found - using defaults (see hub/.env.template).')
}
// Same precedence as the hub itself (hub/paths.py load_env_file), so the banner and the preload talk about the hub that
// really starts: hub/.env wins, except for the where-this-hub-lives keys and a non-empty token set in the shell.
const PROCESS_WINS = ['HUB_PORT', 'HUB_HOST', 'IRIS_HOME', 'IRIS_ISOLATED', 'IRIS_ENV', 'PYTHON']
const env = { ...process.env, ...loadEnvFile(envPath) }
for (const key of PROCESS_WINS) if (process.env[key] !== undefined) env[key] = process.env[key]
if ((process.env.IRIS_TOKEN || '').trim()) env.IRIS_TOKEN = process.env.IRIS_TOKEN

// Models to preload: the roles in hub/models.json (fast first, agent LAST so the expensive agent model is the
// one left resident - same order as hub/models.py warm). The legacy OLLAMA_MODEL is only used when
// models.json is absent; a stale value in hub/.env must never load a model nobody asked for.
const hasModelsJson = existsSync(join(root, 'hub', 'models.json'))

// Same location logic as hub/logs.py (IRIS_LOG_DIR overrides).
function logFilePath() {
  const dir =
    env.IRIS_LOG_DIR ||
    (process.platform === 'win32'
      ? join(env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'IRIS', 'logs')
      : join(homedir(), '.local', 'state', 'iris', 'logs'))
  return join(dir, 'hub.log')
}

const openaiBase = env.OLLAMA_BASE_URL || 'http://localhost:11434/v1'
const ollamaBase = openaiBase.replace(/\/v1\/?$/, '') // native API root
const port = env.HUB_PORT || '7865'
const py = resolvePython(env.PYTHON) || { cmd: env.PYTHON || 'python', pre: [] }
const python = py.cmd

const MIN_TOKEN_CHARS = 32 // keep in sync with hub/auth.py
const token = (env.IRIS_TOKEN || '').trim()
if (token && token.length < MIN_TOKEN_CHARS) {
  console.error(
    `\n[iris] IRIS_TOKEN in hub/.env is only ${token.length} characters (minimum ${MIN_TOKEN_CHARS}).\n` +
      '       The hub refuses to start with a weak shared secret.\n' +
      '       Fix it with:  python scripts/setup.py --force   (generates a strong token and updates every client)\n',
  )
  process.exit(1)
}

const children = []
let shuttingDown = false

function shutdown(code = 0) {
  if (shuttingDown) return
  shuttingDown = true
  for (const c of children) {
    try {
      c.kill()
    } catch (err) {
      console.warn(`[iris] failed to stop child process: ${err.message}`)
    }
  }
  process.exit(code)
}
process.on('SIGINT', () => shutdown(0))
process.on('SIGTERM', () => shutdown(0))

async function ollamaUp() {
  try {
    const res = await fetch(`${ollamaBase}/api/tags`, { signal: AbortSignal.timeout(1500) })
    return res.ok
  } catch {
    return false
  }
}

async function waitFor(fn, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (await fn()) return
    await new Promise((r) => setTimeout(r, 500))
  }
  throw new Error(`timed out waiting for ${label}`)
}

async function ensureOllama() {
  if (await ollamaUp()) {
    console.log(`[iris] Ollama already running at ${ollamaBase}`)
    return
  }
  console.log('[iris] starting Ollama...')
  const proc = spawn('ollama', ['serve'], { stdio: 'ignore', env: process.env, windowsHide: true })
  proc.on('error', (err) => {
    console.error(
      `[iris] could not launch "ollama": ${err.message}.\n` +
        '       IRIS needs Ollama for its language models. Install it from https://ollama.com/download, open a new\n' +
        '       terminal and run this again.',
    )
    shutdown(1)
  })
  children.push(proc)
  await waitFor(ollamaUp, 30_000, 'Ollama to come up')
  console.log('[iris] Ollama is up')
}

function preloadList() {
  const roles = modelRoles()
  const list = ['fast', 'agent'].map((r) => roles[r]).filter(Boolean)
  if (!hasModelsJson && env.OLLAMA_MODEL) list.push(env.OLLAMA_MODEL)
  if (!list.length) list.push('llama3.1:8b')
  return [...new Set(list)]
}

// ONE num_ctx per model, same as hub/models.py num_ctx_for: models.json "num_ctx" override, else the max
// over the roles that use the model. A different value here makes Ollama RELOAD the model on the first
// real call (the load/evict churn that preceded the wedges).
const ROLE_CTX = { fast: 8192, agent: 16384, code: 16384, vision: 8192 }
function numCtxFor(model) {
  try {
    const data = JSON.parse(readFileSync(join(root, 'hub', 'models.json'), 'utf8'))
    if (data.num_ctx && data.num_ctx[model]) return Number(data.num_ctx[model])
    let best = 0
    for (const [role, chain] of Object.entries(data.roles || {})) {
      const list = chain.length ? chain : role === 'code' || role === 'fast' ? data.roles.agent || [] : []
      if (list.includes(model)) best = Math.max(best, ROLE_CTX[role] || 0)
    }
    return best || 8192
  } catch {
    return 8192
  }
}

async function preloadModel(model) {
  // Loading the weights into VRAM now means the first chat message isn't slow.
  console.log(`[iris] loading model ${model} into memory (first run may take a while)...`)
  try {
    const res = await fetch(`${ollamaBase}/api/generate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, prompt: '', keep_alive: '30m', stream: false, options: { num_ctx: numCtxFor(model) } }),
      signal: AbortSignal.timeout(300_000),
    })
    if (!res.ok) {
      const body = await res.text()
      console.warn(`[iris] model preload failed (${res.status}): ${body.slice(0, 200)}`)
      console.warn(`[iris] if the model is missing, run: ollama pull ${model}`)
      return
    }
    console.log('[iris] model loaded')
  } catch (err) {
    console.warn(`[iris] model preload skipped: ${err.message}`)
  }
}

function modelRoles() {
  try {
    const roles = JSON.parse(readFileSync(join(root, 'hub', 'models.json'), 'utf8')).roles || {}
    return Object.fromEntries(Object.entries(roles).filter(([, v]) => v.length).map(([k, v]) => [k, v[0]]))
  } catch {
    return {}
  }
}

async function hubUp() {
  try {
    const res = await fetch(`http://127.0.0.1:${port}/status`, { signal: AbortSignal.timeout(1500) })
    return res.ok
  } catch {
    return false
  }
}

// Something already listening (another hub, or any other program) would only surface as a socket error after the models
// were loaded. A connect probe is used because Windows lets a second listener bind beside a wildcard one.
function portTaken() {
  return new Promise((resolve) => {
    const sock = connect({ host: '127.0.0.1', port: Number(port) })
    const done = (taken) => {
      sock.destroy()
      resolve(taken)
    }
    sock.setTimeout(1500, () => done(false))
    sock.once('connect', () => done(true))
    sock.once('error', () => done(false))
  })
}

async function checkPort() {
  if (!['', '127.0.0.1', 'localhost', '0.0.0.0'].includes(env.HUB_HOST || '') || !(await portTaken())) return
  const what = (await hubUp()) ? 'an IRIS hub is already running there' : 'another program is using it'
  throw new Error(
    `port ${port} is busy: ${what}.\n` +
      '       Stop it (for a hub: close its window), or pick another port: add HUB_PORT=<number> to hub/.env.\n' +
      `       Find the program with: netstat -ano | findstr :${port}`,
  )
}

async function residentModels() {
  try {
    const res = await fetch(`${ollamaBase}/api/ps`, { signal: AbortSignal.timeout(2000) })
    return ((await res.json()).models || []).map((m) => m.name)
  } catch {
    return []
  }
}

async function printBanner() {
  try {
    await waitFor(hubUp, 90_000, 'the hub to answer on /status')
  } catch (err) {
    console.warn(`[iris] ${err.message}; check the output above (or run: npm run doctor)`)
    return
  }
  const resident = await residentModels()
  const host = env.HUB_HOST || '127.0.0.1'
  const shown = host === '0.0.0.0' ? 'localhost' : host
  const tokenLine = !token
    ? 'not set - this machine only (run: python scripts/setup.py to enable other devices)'
    : `set (${token.length} characters)`
  const lines = [
    '',
    '  IRIS hub is ready',
    '  ------------------------------------------------------------',
    `  Web UI    http://${shown}:${port}`,
    `  Clients   ws://${shown}:${port}/ws`,
    `  Token     ${tokenLine}`,
    `  Ollama    ${ollamaBase}`,
    `  Log file  ${logFilePath()}   (python -m hub log --follow)`,
    ...Object.entries(modelRoles()).map(
      ([role, m]) => `  ${role.padEnd(9)} ${m}${resident.includes(m) ? '  (loaded)' : '  (loads on first use)'}`,
    ),
    '  ------------------------------------------------------------',
    '  Open the app:  npm run client      Diagnose:  npm run doctor',
    '',
  ]
  console.log(lines.join('\n'))
}

function startHub() {
  console.log(`[iris] starting hub on port ${port} (host ${env.HUB_HOST || '127.0.0.1'})`)
  const hub = spawn(py.cmd, [...py.pre, '-m', 'hub'], {
    cwd: root,
    stdio: 'inherit',
    env: { ...process.env, KERAS_BACKEND: process.env.KERAS_BACKEND || 'torch' },
  })
  hub.on('error', (err) => {
    console.error(`[iris] could not launch "${python}": ${err.message} (set PYTHON to override)`)
    shutdown(1)
  })
  hub.on('exit', (code) => shutdown(code ?? 0))
  children.push(hub)
  void printBanner()
}

try {
  await checkPort()
  await ensureOllama()
  for (const m of preloadList()) await preloadModel(m)
  startHub()
} catch (err) {
  console.error(`[iris] startup failed: ${err.message}`)
  shutdown(1)
}
