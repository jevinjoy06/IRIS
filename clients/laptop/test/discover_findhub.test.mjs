// First-run "Find your hub": the scan's two ports (live :7865, staging :7866) through to the arguments sent to pairing.
// The probe is a fake `get`: nothing here opens a socket, so a real hub on those ports is never touched.
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const here = path.dirname(fileURLToPath(import.meta.url))
const { discoverHubs } = require('../electron/lib/discover.js')
const { pairingWords } = require('../electron/lib/safety_words.js')
const S = require('../electron/onboarding-steps.js')

const CODE = 'bcdf-ghjk'
const pubOf = (key) => crypto.createPublicKey(key).export({ format: 'der', type: 'spki' }).subarray(-32).toString('base64url')

function fakeHubs(byPort, log) {
  return async ({ host, port, path: p }) => {
    log.push({ host, port, path: p.split('?')[0] })
    const hub = byPort[port]
    if (!hub) return null
    const nonce = new URL(`http://x${p}`).searchParams.get('nonce')
    const sig = crypto.sign(null, Buffer.from(['iris-hub-key-v1', nonce, `${host}:${port}`, ''].join('|')), hub.key).toString('base64url')
    return { hub_id: `hub-${port}`, pubkey: pubOf(hub.key), sig, env: hub.env }
  }
}

test('the wizard scans exactly the live and staging ports', () => {
  const shell = fs.readFileSync(path.join(here, '..', 'electron', 'shell.js'), 'utf8')
  assert.match(shell, /discoverHubs\(\{ ports: \[7865, 7866\] \}\)/)
})

test('live and staging hubs on one PC are listed apart; pairing args need a pick, a code and confirmed words', async () => {
  const log = []
  const byPort = {
    7865: { key: crypto.generateKeyPairSync('ed25519').privateKey, env: 'production' },
    7866: { key: crypto.generateKeyPairSync('ed25519').privateKey }, // older hub, no env field: the port labels it
  }
  const res = await discoverHubs({ status: { missing: true }, ports: [7865, 7866], get: fakeHubs(byPort, log) })
  assert.deepEqual(log.map((r) => `${r.host}:${r.port}${r.path}`).sort(), ['127.0.0.1:7865/api/hub-identity', '127.0.0.1:7866/api/hub-identity'])
  assert.deepEqual(res.hubs.map((h) => [h.port, S.hubCard(h).badge]), [[7865, 'PRODUCTION'], [7866, 'STAGING']])

  let st = S.findhub.found(S.findhub.init(), res)
  assert.equal(S.findhub.args(st, CODE), null) // two hubs: nothing is picked for the owner
  st = S.findhub.pick(st, 1)
  assert.equal(S.findhub.args(st, CODE), null) // words not shown yet
  const words = pairingWords(res.hubs[1].pubkey, S.findhub.cleanCode(CODE))
  assert.notDeepEqual(words, pairingWords(res.hubs[0].pubkey, S.findhub.cleanCode(CODE))) // the words tell the two hubs apart
  st = S.findhub.showWords(st, words)
  assert.equal(S.findhub.args(st, CODE), null) // shown but not confirmed
  assert.equal(S.findhub.args(S.findhub.confirmWords(st, false), CODE), null) // "they differ"
  assert.deepEqual(S.findhub.args(S.findhub.confirmWords(st, true), CODE),
    { hubUrl: 'ws://127.0.0.1:7866/ws', code: 'BCDFGHJK', confirmedWords: words, insecure: false })
})
