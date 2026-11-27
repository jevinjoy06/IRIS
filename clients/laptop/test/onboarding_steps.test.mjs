// First-run wizard step machine (R2-12 W2): pure logic, resume, optional steps, about-me facts, checklist rows.
import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const require = createRequire(import.meta.url)
const S = require('../electron/onboarding-steps.js')
const DIR = path.dirname(fileURLToPath(import.meta.url))

test('hub role walks runtime > ollama > hardware > models > health > devices > optional steps > done; remote finds its hub', () => {
  assert.deepEqual(S.flow('hub'), ['role', 'runtime', 'ollama', 'hardware', 'models', 'health', 'devices', 'connectors', 'privacy', 'about', 'samples', 'done'])
  assert.deepEqual(S.flow('remote').slice(0, 4), ['role', 'findhub', 'pairing', 'connectors'])
  let s = S.chooseRole(S.fresh(), 'hub')
  assert.equal(s.step, 'runtime')
  assert.deepEqual(s.done, ['role'])
  const seen = []
  for (let i = 0; i < 12 && s.step !== 'done'; i++) { s = S.next(s); seen.push(s.step) }
  assert.deepEqual(seen, ['ollama', 'hardware', 'models', 'health', 'devices', 'connectors', 'privacy', 'about', 'samples', 'done'])
  assert.equal(S.next(s).step, 'done') // stays at the end
})

test('back never goes before the role step; changing role resets the flow', () => {
  let s = S.chooseRole(S.fresh(), 'remote')
  assert.equal(s.step, 'findhub')
  s = S.next(s)
  assert.equal(s.step, 'connectors') // the typed-address fallback is skipped
  assert.equal(S.back(s).step, 'findhub')
  s = S.back(S.back(S.back(s)))
  assert.equal(s.step, 'role')
  const again = S.chooseRole({ ...s, done: ['role', 'pairing', 'connectors'] }, 'hub')
  assert.deepEqual(again.done, ['role'])
  assert.equal(S.chooseRole(s, 'admin').role, 'remote') // an unknown role changes nothing
})

test('only the optional steps can be skipped, and a skip does not count as done', () => {
  let s = { v: 2, role: 'hub', step: 'models', done: ['role'] }
  assert.equal(S.skip(s).step, 'models')
  s = { ...s, step: 'about' }
  const k = S.skip(s)
  assert.equal(k.step, 'samples')
  assert.ok(!k.done.includes('about'))
})

test('resume: saved progress round-trips and junk falls back to a fresh start', () => {
  const s = S.next(S.chooseRole(S.fresh(), 'hub'))
  assert.deepEqual(S.sanitize(S.serialize(s)), s)
  for (const bad of [null, '', '{', '{"v":1}', 42, { v: 2, role: 'x', step: 'done' }, { v: 2, role: 'hub', step: 'pairing' }]) {
    const r = S.sanitize(bad)
    assert.ok(S.flow(r.role).includes(r.step))
    if (!r.role) assert.equal(r.step, 'role')
  }
  assert.equal(S.sanitize({ v: 2, role: 'hub', step: 'pairing' }).step, 'role') // a step from the other flow
  assert.deepEqual(S.sanitize({ v: 2, role: 'hub', step: 'about', done: ['about', 'about', 'nope', 'done'] }).done, ['about'])
})

test('saved progress holds no secret field', () => {
  const s = JSON.parse(S.serialize({ v: 2, role: 'remote', step: 'findhub', done: ['role'], token: 'secret', hub_token: 'x' }))
  assert.deepEqual(Object.keys(s).sort(), ['done', 'role', 'step', 'v'])
})

test('progress marks current and done steps and the optional ones', () => {
  const p = S.progress({ v: 2, role: 'hub', step: 'connectors', done: ['role', 'models'] })
  assert.ok(!S.progress({ v: 2, role: 'remote', step: 'findhub', done: [] }).some((x) => x.id === 'pairing')) // fallback hidden unless current
  assert.equal(p.find((x) => x.id === 'connectors').current, true)
  assert.equal(p.find((x) => x.id === 'models').done, true)
  assert.equal(p.find((x) => x.id === 'about').optional, true)
  assert.equal(p.find((x) => x.id === 'models').optional, false)
  assert.ok(!p.some((x) => x.id === 'done'))
})

test('about-me: one fact per line, trimmed, de-duplicated, bounded', () => {
  const lines = ['- I study chemistry', '  I study chemistry  ', '', '* I like short answers', 'x'.repeat(301), 'a\u0007b']
  assert.deepEqual(S.factsFromText(lines.join('\n')), ['I study chemistry', 'I like short answers', 'a b'])
  assert.equal(S.factsFromText(Array.from({ length: 40 }, (_, i) => `fact ${i}`).join('\n')).length, S.MAX_FACTS)
  assert.deepEqual(S.factsFromText(null), [])
})

test('checklist rows come only from the named step and are bounded', () => {
  const c = { steps: { connectors: [{ name: 'Google', status: 'INFO', detail: 'not set up', hint: 'optional' }, { name: 'MCP', status: 'WARN', detail: 'x'.repeat(500), hint: 'fix it' }], privacy: [{ name: 'Config', status: 'PASS', detail: 'ok' }] } }
  const rows = S.checklistRows(c, 'connectors')
  assert.deepEqual(rows.map((r) => [r.name, r.ok]), [['Google', true], ['MCP', false]])
  assert.equal(rows[1].text.length, 200)
  assert.deepEqual(S.checklistRows(c, 'about'), [])
  assert.deepEqual(S.checklistRows(null, 'connectors'), [])
})

test('the wizard page loads the step module before the renderer and keeps a strict CSP', () => {
  const html = fs.readFileSync(path.join(DIR, '../electron/onboarding.html'), 'utf8')
  assert.ok(html.indexOf('onboarding-steps.js') > 0 && html.indexOf('onboarding-steps.js') < html.indexOf('"onboarding.js"'))
  assert.match(html, /script-src 'self'/)
  assert.doesNotMatch(html, /<script>[^<]/)
})

test('main process proxies only the five setup calls (checklist, facts, settings, remote-access get/post)', () => {
  const sh = fs.readFileSync(path.join(DIR, '../electron/shell.js'), 'utf8')
  const m = /SETUP_CALLS = new Set\(\[([^\]]+)\]\)/.exec(sh)
  assert.ok(m)
  assert.deepEqual(m[1].split(',').map((x) => x.trim().replace(/'/g, '')).sort(), ['GET /api/setup/checklist', 'GET /api/setup/remote_access', 'PATCH /api/settings', 'POST /api/setup/facts', 'POST /api/setup/remote_access'])
  // the hardware tier and discovery run in the main process with fixed argv; the page never supplies a path or a command
  assert.match(sh, /\/\^T\[1-4\]\$\/\.test\(String\(tier\)\)/)
  assert.match(fs.readFileSync(path.join(DIR, '../electron/onboarding-preload.js'), 'utf8'), /api: call\('api'\)/)
})

test('owner name: optional, trimmed, same rule as the hub', () => {
  assert.deepEqual(S.cleanName('  Alex  '), { ok: true, value: 'Alex', error: '' })
  assert.equal(S.cleanName('').ok, true)
  assert.equal(S.cleanName(null).value, '')
  for (const bad of ['1234', 'Alex; drop', 'a'.repeat(31), '{OWNER}']) assert.equal(S.cleanName(bad).ok, false, bad)
  for (const ok of ["O'Brien", 'Mary-Jane', 'Zoe']) assert.equal(S.cleanName(ok).ok, true, ok)
})

test('the wizard asks for the name on the About you step and saves it through the allow-listed settings call', () => {
  const html = fs.readFileSync(path.join(DIR, '../electron/onboarding.html'), 'utf8')
  assert.match(html, /What should IRIS call you\?/)
  assert.match(fs.readFileSync(path.join(DIR, '../electron/onboarding.js'), 'utf8'), /path: '\/api\/settings', body: \{ owner_name/)
})
