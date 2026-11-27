#!/usr/bin/env node
// Runs Python with the given args, trying `python`, then `python3`, then the Windows `py -3` launcher.
// Usage: node scripts/py.mjs scripts/setup.py --client-only ...
// Also exports resolvePython() for the other launcher scripts.

import { spawn, spawnSync } from 'node:child_process'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')

function works(cmd, pre) {
  try {
    const r = spawnSync(cmd, [...pre, '--version'], { stdio: 'ignore', windowsHide: true })
    return !r.error && r.status === 0
  } catch {
    return false
  }
}

/** { cmd, pre } where pre are leading args (e.g. ['-3'] for the py launcher), or null. */
export function resolvePython(preferred) {
  const candidates = []
  if (preferred) candidates.push([preferred, []])
  candidates.push(['python', []], ['python3', []])
  if (process.platform === 'win32') candidates.push(['py', ['-3']])
  for (const [cmd, pre] of candidates) if (works(cmd, pre)) return { cmd, pre }
  return null
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const py = resolvePython(process.env.PYTHON)
  if (!py) {
    console.error('[iris] Python not found. Install Python 3.11+ from python.org (on Windows the "py" launcher also works).')
    process.exit(127)
  }
  const child = spawn(py.cmd, [...py.pre, ...process.argv.slice(2)], { cwd: root, stdio: 'inherit' })
  child.on('error', (err) => {
    console.error(`[iris] could not launch ${py.cmd}: ${err.message}`)
    process.exit(1)
  })
  child.on('exit', (code, signal) => process.exit(code ?? (signal ? 1 : 0)))
}
