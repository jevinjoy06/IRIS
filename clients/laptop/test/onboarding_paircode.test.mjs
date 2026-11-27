// R4-01c: the hub wizard ends with an inline pair code for the next device (hub PC only), not a pointer to Settings.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const S = require('../electron/onboarding-steps.js')
const read = (p) => fs.readFileSync(new URL(p, import.meta.url), 'utf8')

const ticket = (over = {}) => ({ id: 'abc123', code: 'BCDF-GHJK', words: ['kipuze', 'maridi', 'tolebu', 'sanoki'], hub_display_name: 'IRIS on DESKTOP', listening_beyond_loopback: true, qr_payload: 'iris://x', ...over })

test('pairCodeView keeps only what the screen shows', () => {
  const v = S.pairCodeView(ticket())
  assert.deepEqual(v, { code: 'BCDF-GHJK', words: ['kipuze', 'maridi', 'tolebu', 'sanoki'], name: 'IRIS on DESKTOP', reachable: true })
  assert.equal('qr_payload' in v, false)
  assert.equal(S.pairCodeView(ticket({ listening_beyond_loopback: false })).reachable, false)
  const six = ['a', 'b', 'c', 'd', 'e', 'f'].map((x) => x + 'x')
  assert.deepEqual(S.pairCodeView(ticket({ pairing_words: six })).words, six) // the six per-pairing words win over the four public ones
  assert.equal(S.pairCodeView(ticket({ pairing_words: ['aa', 'bb', 'cc'] })).words.length, 4) // a bad six-list falls back to the four
  assert.equal(S.pairCodeView(ticket({ words: six })), null) // six words only count as the per-pairing field
})

test('pairCodeView refuses anything that is not a code with 4 to 6 plain words', () => {
  for (const bad of [null, undefined, 'x', {}, ticket({ code: 'bcdf-ghjk' }), ticket({ code: 'BCDFGHJK' }), ticket({ code: '<img src=x>' }), ticket({ code: 5 }),
    ticket({ words: [] }), ticket({ words: ['one', 'two', 'three'] }), ticket({ words: ['<b>x</b>', 'aa', 'bb', 'cc'] }), ticket({ words: 'kipuze maridi' }), ticket({ words: ['kipuze', 'maridi', 'tolebu', 'sanoki', 'a1', 'b'] }),
    ticket({ words: ['a'.repeat(13), 'bb', 'cc', 'dd'] })]) {
    assert.equal(S.pairCodeView(bad), null, JSON.stringify(bad))
  }
})

test('the display name is cleaned and capped, with a plain fallback', () => {
  assert.equal(S.pairCodeView(ticket({ hub_display_name: '<script>alert(1)</script>\n' })).name, 'scriptalert(1)/script')
  assert.equal(S.pairCodeView(ticket({ hub_display_name: 'x'.repeat(500) })).name.length, 64)
  assert.equal(S.pairCodeView(ticket({ hub_display_name: 42 })).name, 'this PC')
  assert.equal(S.pairCodeView(ticket({ hub_display_name: '' })).name, 'this PC')
})

test('the wizard wiring: code on the final screen for the hub role only, ticket owned by the main process, cancelled on leaving', () => {
  const shell = read('../electron/shell.js')
  assert.match(shell, /ob\.handle\('onboard:pair-code'/)
  assert.match(shell, /config\.role !== 'hub'/) // a remote PC can never mint
  assert.match(shell, /\/api\/oauth\/pair_tickets\/\$\{id\}/) // the id is the one this process stored
  assert.doesNotMatch(shell, /onboard:pair-code[^\n]*\(_e, \{/) // the page passes no ticket id
  assert.match(shell, /ob\.handle\('onboard:done', async \(\) => \{\s*await dropTicket\(\)/)
  assert.match(shell, /win\.on\('closed', \(\) => \{\s*dropTicket\(\)/)
  const js = read('../electron/onboarding.js')
  assert.match(js, /if \(state\.role !== 'hub'\) return/)
  assert.match(js, /text\(\$\('d-code'\), r\.code\)/) // textContent, never innerHTML
  assert.doesNotMatch(js.slice(js.indexOf('async function showPairCode')), /innerHTML/)
  const html = read('../electron/onboarding.html')
  assert.match(html, /id="d-code"/)
  assert.doesNotMatch(html, /open IRIS &gt; Settings &gt; Devices &gt; Pair a device/)
  assert.match(read('../electron/onboarding-preload.js'), /pairCode: call\('pair-code'\)/)
})

test('the generic wizard API allow-list did not widen to ticket routes', () => {
  const shell = read('../electron/shell.js')
  const m = shell.match(/const SETUP_CALLS = new Set\(\[([^\]]*)\]/)
  assert.ok(m)
  assert.doesNotMatch(m[1], /pair_tickets/)
})
