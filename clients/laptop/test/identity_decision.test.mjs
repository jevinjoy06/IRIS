// SA-AUTH-04: the hub-identity decision is shared with the Python client (tests/data/identity_decision_cases.json is verified
// by tests/test_fix_auth.py against oauth_client.verify_identity_body). Every row must give the same answer in both.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const require = createRequire(import.meta.url)
const { verifyIdentityBody, OAuthSession, OAuthError } = require('../electron/oauth_core.js')
const here = path.dirname(fileURLToPath(import.meta.url))
const vectors = JSON.parse(fs.readFileSync(path.join(here, '..', '..', '..', 'tests', 'data', 'identity_decision_cases.json'), 'utf8'))

for (const c of vectors.cases) {
  test(`identity decision: ${c.name} -> ${c.expect ? 'accept' : 'refuse'}`, () => {
    assert.equal(verifyIdentityBody(c.body, c.nonce, c.host, c.chan), c.expect)
  })
}

test('verifiedIdentity refuses a hub that omits or zeroes sas, with no fallback to public words', async () => {
  const good = vectors.cases[0]
  const noSas = { ...good.body }
  delete noSas.sas
  for (const body of [{ ...good.body, sas: 0 }, noSas]) {
    const s = new OAuthSession({
      hubUrl: 'ws://100.64.0.7:7865/ws',
      store: { load: () => null, save() {}, clear() {} },
      fetchImpl: async () => ({ status: 200, json: async () => body }),
    })
    await assert.rejects(() => s.verifiedIdentity(), (e) => e instanceof OAuthError && e.code === 'identity_unsigned')
  }
})
