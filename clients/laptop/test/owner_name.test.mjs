import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { cleanOwnerName, OWNER_NAME_MAX } from '../src/lib/ownerName.js'

const DIR = path.dirname(fileURLToPath(import.meta.url))

test('owner name: empty clears, valid names pass, junk is rejected', () => {
  assert.deepEqual(cleanOwnerName('  Alex   Q '), { ok: true, value: 'Alex Q', error: '' })
  assert.equal(cleanOwnerName('').ok, true)
  assert.equal(cleanOwnerName(undefined).value, '')
  assert.equal(cleanOwnerName('x'.repeat(OWNER_NAME_MAX + 1)).ok, false)
  for (const bad of ['42', 'Alex\u0000', '<b>Alex</b>', '{OWNER}']) assert.equal(cleanOwnerName(bad).ok, false, bad)
  assert.equal(cleanOwnerName("D'Arcy-Smith Jr.").ok, true)
})

test('Settings has the name field and the mock hub persists it', () => {
  const view = fs.readFileSync(path.join(DIR, '../src/views/SettingsView.jsx'), 'utf8')
  assert.match(view, /What should IRIS call you\?/)
  assert.match(view, /owner_name/)
  const mock = fs.readFileSync(path.join(DIR, '../mock-hub/server.js'), 'utf8')
  assert.match(mock, /owner_name/)
})
