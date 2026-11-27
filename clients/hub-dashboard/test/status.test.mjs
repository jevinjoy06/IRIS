import test from 'node:test'
import assert from 'node:assert/strict'
import { describeConnection, nextBackoff } from '../src/lib/status.mjs'

const URL_ = 'http://localhost:7865'
const up = { ok: true }
const down = { ok: false, kind: 'unreachable', message: 'connect ECONNREFUSED' }

test('connected: ws open and polling ok', () => {
  const c = describeConnection({ wsOpen: true, poll: up }, URL_)
  assert.equal(c.level, 'connected')
  assert.equal(c.side, 'none')
})

test('hub down: says "hub unreachable at <url>" and blames the hub, not the dashboard', () => {
  const c = describeConnection({ wsOpen: false, poll: down }, URL_)
  assert.equal(c.level, 'offline')
  assert.equal(c.side, 'hub')
  assert.match(c.headline, /hub unreachable at http:\/\/localhost:7865/)
  assert.match(c.detail, /dashboard itself is running/)
})

test('only the websocket is down: hub is up, link reconnecting', () => {
  const c = describeConnection({ wsOpen: false, poll: up }, URL_)
  assert.equal(c.level, 'reconnecting')
  assert.equal(c.side, 'link')
  assert.match(c.headline, /hub at http:\/\/localhost:7865 is up/)
})

test('ws open but polling dead is still flagged', () => {
  const c = describeConnection({ wsOpen: true, poll: down }, URL_)
  assert.equal(c.level, 'reconnecting')
  assert.equal(c.side, 'hub')
})

test('computer offline is blamed on the dashboard side', () => {
  const c = describeConnection({ online: false, wsOpen: false, poll: down }, URL_)
  assert.equal(c.side, 'dashboard')
  assert.match(c.headline, /offline/)
})

test('credentials refused: auth level with the token problem when known', () => {
  const a = describeConnection({ wsOpen: false, poll: { ok: false, kind: 'unauthorized', message: 'x' }, tokenError: 'cannot read local_owner.key' }, URL_)
  assert.equal(a.level, 'auth')
  assert.match(a.detail, /local_owner\.key/)
  assert.equal(describeConnection({ wsAuthFailed: true }, URL_).level, 'auth')
})

test('first load before any answer is "connecting", not an error', () => {
  const c = describeConnection({ wsOpen: false, poll: null }, URL_)
  assert.equal(c.level, 'reconnecting')
  assert.match(c.headline, /connecting to the hub at/)
})

test('hub erroring (5xx) is distinct from unreachable', () => {
  const c = describeConnection({ wsOpen: true, poll: { ok: false, kind: 'http', message: 'hub answered 500' } }, URL_)
  assert.match(c.headline, /up but erroring/)
})

test('backoff doubles then caps at 15s', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5, 50].map(nextBackoff), [1000, 2000, 4000, 8000, 15000, 15000, 15000])
})
