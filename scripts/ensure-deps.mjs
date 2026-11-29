#!/usr/bin/env node
// Makes sure every dependency in a package.json really is in node_modules at a satisfying version. A first install uses
// `npm ci` (exactly the lockfile); a repair uses `npm install --no-save`. Neither rewrites a tracked file.
//
// Usage: node scripts/ensure-deps.mjs [--check] [dir ...]     (default dir: clients/laptop)
//   --check   only report (exit 1 if anything is missing/stale); never installs
// Used by setup.py and by `npm run client|laptop|all` so a package.json that gained dependencies
// after node_modules was created (e.g. new @fontsource-* packages) is repaired automatically.

import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const STAMP = '.iris-deps-hash'

// What the app's tools need (electron and vite say so in their own "engines").
export const MIN_NODE = '22.12.0'

/** A sentence saying why this Node is too old for the app, or null. */
export function nodeProblem(version = process.versions.node) {
  const have = String(version).split('.').map(Number)
  const need = MIN_NODE.split('.').map(Number)
  const old = have[0] < need[0] || (have[0] === need[0] && have[1] < need[1])
  return old ? `IRIS's app needs Node.js ${MIN_NODE} or newer; this is ${version}. Install the current LTS from https://nodejs.org` : null
}

const parseV = (v) => {
  const m = String(v).match(/^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?/)
  return m ? [Number(m[1]), Number(m[2] || 0), Number(m[3] || 0)] : null
}
const cmp = (a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]

/** Small semver check: exact, ^, ~, >=, >, *, x. Unknown range syntax counts as satisfied (existence only). */
export function satisfies(version, range) {
  const v = parseV(version)
  if (!v) return true
  const r = String(range || '*').trim()
  if (r === '' || r === '*' || r === 'latest' || /^[xX]$/.test(r)) return true
  if (/[|\s]/.test(r) && !/^>=?\s*[\d.]+$/.test(r)) return true
  const op = (r.match(/^(\^|~|>=|>|=)?/) || [''])[0]
  const base = parseV(r.slice(op.length))
  if (!base) return true
  const c = cmp(v, base)
  if (op === '' || op === '=') return /^\d+\.\d+\.\d+/.test(r) ? c === 0 : cmp(v, base) >= 0 && v[0] === base[0]
  if (op === '>=') return c >= 0
  if (op === '>') return c > 0
  if (op === '~') return c >= 0 && v[0] === base[0] && v[1] === base[1]
  // caret: lock the left-most non-zero part
  if (c < 0) return false
  if (base[0] > 0) return v[0] === base[0]
  if (base[1] > 0) return v[0] === 0 && v[1] === base[1]
  return v[0] === 0 && v[1] === 0 && v[2] === base[2]
}

const sha = (text) => createHash('sha256').update(text).digest('hex')

/** { problems: string[], hashOk: boolean } for one app directory. */
export function inspect(dir) {
  const pkgPath = join(dir, 'package.json')
  const text = readFileSync(pkgPath, 'utf8')
  const pkg = JSON.parse(text)
  const problems = []
  for (const [name, range] of Object.entries({ ...pkg.dependencies, ...pkg.devDependencies })) {
    const p = join(dir, 'node_modules', ...name.split('/'), 'package.json')
    if (!existsSync(p)) {
      problems.push(`${name} is missing`)
      continue
    }
    try {
      const have = JSON.parse(readFileSync(p, 'utf8')).version
      if (!satisfies(have, range)) problems.push(`${name} ${have} does not satisfy ${range}`)
    } catch {
      problems.push(`${name} has an unreadable package.json`)
    }
  }
  let stamp = ''
  try {
    stamp = readFileSync(join(dir, 'node_modules', STAMP), 'utf8').trim()
  } catch {
    /* no stamp yet */
  }
  return { problems, hash: sha(text), hashOk: stamp === sha(text) }
}

function writeStamp(dir, hash) {
  try {
    writeFileSync(join(dir, 'node_modules', STAMP), hash + '\n')
  } catch (err) {
    console.warn(`[iris] could not record install state in ${dir}: ${err.message}`)
  }
}

/** Returns true when the directory is (now) in a good state. */
export function ensure(dir, { check = false, log = console.log } = {}) {
  const name = dir.startsWith(root) ? dir.slice(root.length + 1) || '.' : dir
  if (!existsSync(join(dir, 'package.json'))) return true
  const { problems, hash, hashOk } = inspect(dir)
  if (!problems.length) {
    if (!hashOk && !check) writeStamp(dir, hash)
    log(`[iris] ${name}: dependencies OK`)
    return true
  }
  log(`[iris] ${name}: ${problems.length} dependency update(s) needed: ${problems.slice(0, 6).join('; ')}${problems.length > 6 ? '; ...' : ''}`)
  if (check) return false
  const tooOld = nodeProblem()
  if (tooOld) {
    console.error(`[iris] ${tooOld}`)
    return false
  }
  const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm'
  const run = (args) => spawnSync(npm, [...args, '--no-audit', '--no-fund'], { cwd: dir, stdio: 'inherit', shell: process.platform === 'win32' })
  const first = !existsSync(join(dir, 'node_modules')) && existsSync(join(dir, 'package-lock.json'))
  log(`[iris] installing the dependencies of ${name} (this can take a few minutes)...`)
  let r = run(first ? ['ci'] : ['install', '--no-save'])
  if (first && !r.error && r.status !== 0) r = run(['install', '--no-save']) // lockfile out of step with package.json
  if (r.error || r.status !== 0) {
    console.error(
      `[iris] npm install failed in ${name}${r.error ? ` (${r.error.message})` : ''}.\n` +
        '       Are you online? Run it by hand to see the error:  cd ' + name + ' && npm install',
    )
    return false
  }
  const after = inspect(dir)
  if (after.problems.length) {
    console.error(`[iris] ${name}: still not satisfied after npm install: ${after.problems.slice(0, 6).join('; ')}`)
    return false
  }
  writeStamp(dir, after.hash)
  log(`[iris] ${name}: dependencies installed`)
  return true
}

if (process.argv[1] && resolve(fileURLToPath(import.meta.url)) === resolve(process.argv[1])) {
  const args = process.argv.slice(2)
  const check = args.includes('--check')
  const dirs = args.filter((a) => !a.startsWith('--')).map((d) => resolve(d))
  if (!dirs.length) dirs.push(join(root, 'clients', 'laptop'))
  let ok = true
  for (const d of dirs) ok = ensure(d, { check }) && ok
  process.exit(ok ? 0 : 1)
}
