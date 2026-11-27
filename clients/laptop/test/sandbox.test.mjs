// Every BrowserWindow must run sandboxed with contextIsolation, and no preload may require
// anything but 'electron' (a sandboxed preload cannot load node built-ins or local modules).
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const EL = path.join(path.dirname(fileURLToPath(import.meta.url)), '../electron')
const read = (f) => fs.readFileSync(path.join(EL, f), 'utf8')

test('no webPreferences disable the sandbox or context isolation', () => {
  for (const f of ['main.js', 'shell.js', 'lib/quickcapture.js']) {
    const src = read(f)
    assert.doesNotMatch(src, /sandbox:\s*false/, f)
    assert.doesNotMatch(src, /contextIsolation:\s*false/, f)
    assert.doesNotMatch(src, /nodeIntegration:\s*true/, f)
  }
})

test('preloads require only electron', () => {
  for (const f of ['preload.js', 'capture-preload.js', 'onboarding-preload.js']) {
    const mods = [...read(f).matchAll(/require\(\s*['"]([^'"]+)['"]\s*\)/g)].map((m) => m[1])
    assert.deepEqual(mods.filter((m) => m !== 'electron'), [], f)
  }
})
