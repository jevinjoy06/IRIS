import test from 'node:test'
import assert from 'node:assert/strict'
import http from 'node:http'
import { hubJson, HubError } from '../src/lib/hubApi.mjs'

function serve(handler) {
  return new Promise((resolve) => {
    const s = http.createServer(handler)
    s.listen(0, '127.0.0.1', () => resolve({ s, base: `http://127.0.0.1:${s.address().port}` }))
  })
}
const kind = (p) => p.then(() => null, (e) => (e instanceof HubError ? e.kind : `other:${e}`))

test('200 JSON passes through and the bearer token is sent', async () => {
  let auth
  const { s, base } = await serve((req, res) => { auth = req.headers.authorization; res.end('{"ok":true}') })
  assert.deepEqual(await hubJson(base, '/x', { token: 'abc' }), { ok: true })
  assert.equal(auth, 'Bearer abc')
  s.close()
})

test('401 and 403 are "unauthorized", 500 is "http", junk body is "badbody"', async () => {
  const codes = { '/a': [401, '{}'], '/b': [403, '{}'], '/c': [500, '{}'], '/d': [200, '<html>'] }
  const { s, base } = await serve((req, res) => { const [c, b] = codes[req.url]; res.writeHead(c).end(b) })
  assert.equal(await kind(hubJson(base, '/a')), 'unauthorized')
  assert.equal(await kind(hubJson(base, '/b')), 'unauthorized')
  assert.equal(await kind(hubJson(base, '/c')), 'http')
  assert.equal(await kind(hubJson(base, '/d')), 'badbody')
  s.close()
})

test('nothing listening is "unreachable"', async () => {
  const { s, base } = await serve(() => {})
  await new Promise((r) => s.close(r))
  assert.equal(await kind(hubJson(base, '/x', { timeoutMs: 1000 })), 'unreachable')
})

test('a hub that accepts but never answers times out as "unreachable" with a clear message', async () => {
  const { s, base } = await serve(() => {})
  const err = await hubJson(base, '/x', { timeoutMs: 150 }).catch((e) => e)
  assert.equal(err.kind, 'unreachable')
  assert.match(err.message, /no answer within/)
  s.closeAllConnections?.()
  s.close()
})
