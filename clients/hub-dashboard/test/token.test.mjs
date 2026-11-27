import test from 'node:test'
import assert from 'node:assert/strict'
import { makeTokenProvider } from '../src/lib/token.mjs'

test('config token wins and never calls main', async () => {
  const p = makeTokenProvider({ hubToken: 'cfg' }, { getToken: () => { throw new Error('should not be called') } })
  assert.deepEqual(await p.get(), { token: 'cfg', error: null })
})

test('no token: asks the main process and passes its error through', async () => {
  const p = makeTokenProvider({}, { getToken: async () => ({ token: null, error: 'cannot read local_owner.key' }) })
  assert.deepEqual(await p.get(), { token: '', error: 'cannot read local_owner.key' })
  const ok = makeTokenProvider({}, { getToken: async () => ({ token: 'iat1.x' }) })
  assert.deepEqual(await ok.get(), { token: 'iat1.x', error: null })
})

test('IPC rejection does not throw into the UI', async () => {
  const p = makeTokenProvider({}, { getToken: async () => { throw new Error('untrusted sender') } })
  assert.deepEqual(await p.get(), { token: '', error: 'untrusted sender' })
})

test('plain browser / dev-mode hub: empty token, no error', async () => {
  assert.deepEqual(await makeTokenProvider({}, null).get(), { token: '', error: null })
})
