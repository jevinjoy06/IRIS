// Every Electron main-process file must at least parse: a stray apostrophe in main.js once shipped (the app would not start)
// because no test loads main.js. `node --check` parses without running the file.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..')

function jsFiles(dir) {
  const out = []
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name)
    if (e.isDirectory()) out.push(...jsFiles(p))
    else if (/\.(c?js)$/.test(e.name)) out.push(p)
  }
  return out
}

test('every file under electron/ parses (node --check)', () => {
  const files = jsFiles(path.join(ROOT, 'electron'))
  assert.ok(files.length > 5, 'no electron files found')
  const bad = []
  for (const f of files) {
    const r = spawnSync(process.execPath, ['--check', f], { encoding: 'utf8' })
    if (r.status !== 0) bad.push(`${path.relative(ROOT, f)}: ${(r.stderr || '').split('\n').slice(0, 3).join(' ')}`)
  }
  assert.deepEqual(bad, [])
})
