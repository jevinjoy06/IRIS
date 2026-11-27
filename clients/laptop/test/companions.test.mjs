// R4-03b: helper supervision. A fake child that crashes N times; the credential is only ever on the helper's stdin.
import test from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { createCompanions, cleanCredential, childEnv, BACKOFF_START_MS, BACKOFF_MAX_MS, GIVE_UP_AFTER, READY_AFTER_MS } = require('../electron/lib/companions.js')

const SECRET = 'irt_fake_refresh_123'
const CRED = { refresh_token: SECRET, grant_id: 'g1', proof_key: 'pk', hub_id: 'h1', hub_key: 'hk', extra: 'dropped' }

function rig(env = { PATH: '/bin', IRIS_TOKEN: 'owner-secret', hub_token: 'x', SOME_API_KEY: 'k', HOME: '/h' }) {
  const calls = []
  const timers = []
  let t = 1_000_000
  const spawn = (cmd, args, opts) => {
    const child = new EventEmitter()
    const written = []
    child.stdin = Object.assign(new EventEmitter(), { end: (s) => written.push(String(s)) })
    child.kill = () => (child.killed = true)
    calls.push({ cmd, args, opts, child, written })
    return child
  }
  const setTimer = (fn, ms) => {
    const h = { fn, ms, cleared: false }
    timers.push(h)
    return h
  }
  const clearTimer = (h) => h && (h.cleared = true)
  const states = []
  const c = createCompanions({ spawn, setTimer, clearTimer, now: () => t, onState: (s) => states.push(s), env })
  const fire = (pred) => {
    const h = timers.filter((x) => !x.cleared && pred(x)).pop()
    assert.ok(h, 'expected timer')
    h.cleared = true
    h.fn()
  }
  return { c, calls, timers, states, fire, advance: (ms) => (t += ms) }
}
const SPEC = { command: 'python', args: ['agent.py'], cwd: '/app', label: 'Actions on this laptop' }

test('the credential goes to stdin once, as one JSON line with only the allowed fields; never argv or env', () => {
  const r = rig()
  r.c.start('agent', SPEC, CRED)
  const call = r.calls[0]
  assert.deepEqual(call.args, ['agent.py', '--token-stdin'])
  assert.equal(call.written.length, 1)
  assert.ok(call.written[0].endsWith('\n'))
  const sent = JSON.parse(call.written[0])
  assert.equal(sent.refresh_token, SECRET)
  assert.equal(sent.extra, undefined)
  assert.ok(!JSON.stringify(call.args).includes(SECRET))
  assert.ok(!JSON.stringify(call.opts.env).includes(SECRET))
  for (const k of Object.keys(call.opts.env)) assert.doesNotMatch(k, /token|secret|api_?key/i)
  assert.equal(call.opts.env.PATH, '/bin')
  assert.deepEqual(call.opts.stdio, ['pipe', 'ignore', 'ignore'])
})

test('after the helper stays up the one-time credential is forgotten; a restart launches without a token', () => {
  const r = rig()
  r.c.start('agent', SPEC, CRED)
  assert.equal(r.c.holdsCredential('agent'), true)
  r.fire((x) => x.ms === READY_AFTER_MS)
  assert.equal(r.c.states().agent.state, 'ready')
  assert.equal(r.c.holdsCredential('agent'), false)
  r.calls[0].child.emit('exit', 1)
  r.fire((x) => x.ms === BACKOFF_START_MS)
  assert.deepEqual(r.calls[1].args, ['agent.py'])
  assert.equal(r.calls[1].written.length, 0)
})

test('a crash before the helper could store its credential retries WITH the credential', () => {
  const r = rig()
  r.c.start('agent', SPEC, CRED)
  r.calls[0].child.emit('exit', 1)
  r.fire((x) => x.ms === BACKOFF_START_MS)
  assert.deepEqual(r.calls[1].args, ['agent.py', '--token-stdin'])
  assert.equal(JSON.parse(r.calls[1].written[0]).refresh_token, SECRET)
})

test('backoff doubles from 1 s to a 60 s cap and gives up after five failures in ten minutes', () => {
  const r = rig()
  r.c.start('voice', { ...SPEC, label: 'Voice' }, null)
  const waits = []
  for (let i = 0; i < GIVE_UP_AFTER - 1; i++) {
    r.calls[i].child.emit('exit', 1)
    const h = r.timers.filter((x) => !x.cleared && x.ms !== READY_AFTER_MS).pop()
    waits.push(h.ms)
    h.cleared = true
    h.fn()
  }
  assert.deepEqual(waits, [1000, 2000, 4000, 8000])
  r.calls[GIVE_UP_AFTER - 1].child.emit('exit', 1)
  const st = r.c.states().voice
  assert.equal(st.state, 'stopped')
  assert.match(st.reason, /Voice stopped: it keeps failing/)
  assert.equal(r.calls.length, GIVE_UP_AFTER)
  assert.ok(BACKOFF_MAX_MS === 60000)
})

test('failures older than ten minutes do not count towards giving up', () => {
  const r = rig()
  r.c.start('agent', SPEC, null)
  for (let i = 0; i < 8; i++) {
    r.calls[i].child.emit('exit', 1)
    r.advance(11 * 60 * 1000)
    const h = r.timers.filter((x) => !x.cleared && x.ms !== READY_AFTER_MS).pop()
    h.cleared = true
    h.fn()
  }
  assert.notEqual(r.c.states().agent.state, 'stopped')
})

test('not installed (voice libraries or models absent) is a state, never a crash loop or a spawn', () => {
  const r = rig()
  r.c.start('voice', { ...SPEC, label: 'Voice', available: false }, CRED)
  assert.equal(r.calls.length, 0)
  assert.equal(r.c.states().voice.state, 'not_installed')
  assert.equal(r.c.holdsCredential('voice'), false)
})

test('stop kills the child, forgets the credential and cancels pending restarts', () => {
  const r = rig()
  r.c.start('agent', SPEC, CRED)
  const child = r.calls[0].child
  r.c.stop('agent')
  assert.equal(child.killed, true)
  assert.equal(r.c.holdsCredential('agent'), false)
  child.emit('exit', 0)
  assert.equal(r.timers.filter((x) => !x.cleared && x.ms === BACKOFF_START_MS).length, 0)
  assert.deepEqual(r.c.states(), {})
})

test('a spawn that throws is handled like a crash and reports a plain reason', () => {
  const timers = []
  const states = []
  const c = createCompanions({ spawn: () => { throw new Error('ENOENT python') }, setTimer: (fn, ms) => (timers.push({ fn, ms }), timers.at(-1)), clearTimer() {}, onState: (s) => states.push(s) })
  c.start('agent', SPEC, null)
  assert.match(states.at(-1).reason, /could not start/)
  assert.equal(timers.at(-1).ms, 1000)
})

test('credential validation: needs a refresh token; oversized or non-string fields are dropped', () => {
  assert.equal(cleanCredential(null), null)
  assert.equal(cleanCredential({ grant_id: 'x' }), null)
  assert.equal(cleanCredential({ refresh_token: '' }), null)
  assert.deepEqual(cleanCredential({ refresh_token: 'a', grant_id: 5, proof_key: 'x'.repeat(5000), hub_id: 'h' }), { refresh_token: 'a', hub_id: 'h' })
  assert.equal(childEnv({ IRIS_TOKEN: 'x', MY_PASSWORD: 'y', OPENAI_API_KEY: 'z', PATH: 'p' }).PATH, 'p')
  assert.deepEqual(Object.keys(childEnv({ IRIS_TOKEN: 'x', MY_PASSWORD: 'y' })), ['PYTHONUTF8'])
})
