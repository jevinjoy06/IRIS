// R4-04b: each diagnosis maps to its copy, the copy equals the shared fixture (and so the Python port), no developer words.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { CONNECTION_COPY, diagnosisIssue, relayNote, healthIssues, LEGACY_AUTH_COPY } from '../src/lib/health.js'

const here = path.dirname(fileURLToPath(import.meta.url))
const FIX = JSON.parse(fs.readFileSync(path.join(here, '..', '..', '..', 'tests', 'fixtures', 'netdiag_cases.json'), 'utf8'))
const BANNED = [/ws:\/\//i, /wss:\/\//i, /token/i, /\.env/i, /config\.json/i, /\bport\b/i, /json/i, /stack/i, /python/i, /\bnpm\b/i, /hub\//i, /HUB_HOST/]

test('the copy table equals the shared fixture, id by id', () => {
  assert.deepEqual(Object.keys(CONNECTION_COPY).sort(), Object.keys(FIX.copy).sort())
  for (const [id, c] of Object.entries(FIX.copy)) assert.deepEqual(CONNECTION_COPY[id], { title: c.title, body: c.body, button: c.button }, id)
})

test('no state, and no legacy line, contains a developer word', () => {
  const texts = [...Object.values(CONNECTION_COPY).flatMap((c) => [c.title, c.body, c.button]), ...Object.values(LEGACY_AUTH_COPY)]
  for (const t of texts) for (const re of BANNED) assert.doesNotMatch(t, re, `${t} matched ${re}`)
})

const diagOf = (expect) => {
  const c = FIX.cases.find((x) => x.expect === expect)
  return { state: expect, id: c.id, facts: { last_seen: '2 h ago', reason: '3 crashes in 10 minutes', peer_name: 'DESKTOP-OWNER' } }
}

test('states 1-9 become banner issues with the right button; 0 and 10 do not', () => {
  const want = { 1: ['link', 'Get Tailscale'], 2: ['open-tailscale', 'Open Tailscale'], 3: null, 4: ['retry', 'Retry'], 5: ['retry', 'Retry'], 6: ['repair', 'Re-pair'], 7: ['repair', 'Pair again'], 8: null, 9: ['rollback', 'Restart normally'] }
  for (const [state, a] of Object.entries(want)) {
    const issue = diagnosisIssue(diagOf(Number(state)))
    assert.ok(issue, `state ${state}`)
    assert.equal(issue.id, `conn-${diagOf(Number(state)).id}`)
    assert.equal(issue.hint, null)
    if (a) assert.deepEqual([issue.actions[0].id, issue.actions[0].label], a)
    else assert.deepEqual(issue.actions, [])
  }
  assert.equal(diagnosisIssue({ state: 0, id: null }), null)
  assert.equal(diagnosisIssue(diagOf(10)), null)
  assert.equal(diagnosisIssue(null), null)
  assert.equal(relayNote(diagOf(10)), 'Connected over Tailscale relay: a bit slower')
  assert.equal(relayNote(diagOf(4)), null)
})

test('interpolation: last seen and the safe-mode reason; Get Tailscale is the allow-listed link', () => {
  assert.equal(diagnosisIssue(diagOf(4)).body, 'Last seen 2 h ago. It may be asleep or turned off.')
  assert.match(diagnosisIssue(diagOf(9)).body, /Because: 3 crashes in 10 minutes\./)
  assert.equal(diagnosisIssue(diagOf(1)).actions[0].href, 'https://tailscale.com/download')
})

test('a diagnosis replaces the generic unreachable banner, but only for the network rungs', () => {
  const conn = { connected: false, lastCloseCode: 1006, everConnected: true, url: 'ws://100.101.102.120:7865/ws', retryAt: null, hasToken: false }
  const none = healthIssues({ conn, models: null, google: null, silentTurns: 0 })
  assert.equal(none[0].id, 'conn-dropped')
  const withDiag = healthIssues({ conn, models: null, google: null, silentTurns: 0, diag: diagOf(4) })
  assert.equal(withDiag[0].id, 'conn-hub-offline')
  assert.equal(withDiag.length, 1)
  // states 8 and 9 are hub-side: they never hide the connection banner logic
  const hubSide = healthIssues({ conn: { ...conn, connected: true, lastCloseCode: null }, models: null, google: null, silentTurns: 0, diag: diagOf(8) })
  assert.ok(!hubSide.some((i) => i.id === 'conn-ollama-degraded'))
})
