// The renderer must build (vite) and the Electron entry points must at least parse.
import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const require = createRequire(import.meta.url)

test('vite build succeeds and emits index.html with relative asset URLs (file:// in Electron)', () => {
  const out = fs.mkdtempSync(path.join(os.tmpdir(), 'dash-build-'))
  const vite = path.join(path.dirname(require.resolve('vite/package.json')), 'bin', 'vite.js')
  const r = spawnSync(process.execPath, [vite, 'build', '--outDir', out, '--emptyOutDir'], { cwd: root, encoding: 'utf8', timeout: 120_000 })
  assert.equal(r.status, 0, r.stdout + r.stderr)
  const html = fs.readFileSync(path.join(out, 'index.html'), 'utf8')
  assert.match(html, /src="\.\/assets\/[^"]+\.js"/)
  assert.ok(fs.readdirSync(path.join(out, 'assets')).some((f) => f.endsWith('.css')))
})

test('electron main/preload/auth parse (node --check)', () => {
  for (const f of ['main.js', 'preload.js', 'auth.js']) {
    const r = spawnSync(process.execPath, ['--check', path.join(root, 'electron', f)], { encoding: 'utf8' })
    assert.equal(r.status, 0, `${f}: ${r.stderr}`)
  }
})

test('the shared oauth core the main process loads exists', () => {
  assert.ok(fs.existsSync(path.join(root, '..', 'laptop', 'electron', 'oauth_core.js')))
  assert.ok(fs.existsSync(path.join(root, '..', 'laptop', 'electron', 'lib', 'oauth_store.js')))
})
