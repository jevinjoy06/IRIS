import test from 'node:test'
import assert from 'node:assert/strict'
import {
  classifyClose, connectionIssue, modelIssues, googleIssue, voiceIssue, healthIssues,
  secondsUntil, displayUrl, isLocalUrl, loadDismissed, saveDismissed, CLOSE,
} from '../src/lib/health.js'
import { normalize } from '../src/lib/models.js'

const base = { connected: false, lastCloseCode: 1006, everConnected: false, url: 'ws://localhost:7865/ws', retryAt: null, hasToken: true }

test('close codes map to plain-language kinds', () => {
  assert.equal(classifyClose(4401), 'auth')
  assert.equal(classifyClose(4403), 'origin')
  assert.equal(classifyClose(4429), 'rate')
  assert.equal(classifyClose(1006), 'unreachable')
  assert.equal(classifyClose(1006, { everConnected: true }), 'dropped')
})

test('unreachable hub shows the URL tried, the start command and a countdown', () => {
  const now = 1_000_000
  const i = connectionIssue({ ...base, retryAt: now + 7400 }, now)
  assert.equal(i.id, 'conn-down')
  assert.equal(i.level, 'block')
  assert.match(i.body, /ws:\/\/localhost:7865\/ws/)
  assert.equal(i.hint, 'npm run hub')
  assert.equal(i.retryIn, 8)
  assert.deepEqual(i.actions.map((a) => a.id), ['retry'])
})

test('remote hub gets network advice instead of "npm run hub"', () => {
  const i = connectionIssue({ ...base, url: 'ws://100.64.0.9:7865/ws' })
  assert.match(i.body, /Tailscale/)
  assert.equal(i.hint, 'npm run doctor')
})

test('4401 on a legacy-token device explains it without file paths and never reveals the token', () => {
  const i = connectionIssue({ ...base, lastCloseCode: 4401, hasToken: true })
  assert.equal(i.id, 'conn-auth')
  assert.match(i.title, /recognize this device/i)
  assert.match(i.body, /Pair this device again/)
  assert.doesNotMatch(i.body, /hub_token|IRIS_TOKEN|\.env|config\.json/)
  assert.equal(i.hint, null)
  const none = connectionIssue({ ...base, lastCloseCode: 4401, hasToken: false })
  assert.match(none.body, /no saved secret/i)
})

test('auth failure wins even if the socket briefly looked open', () => {
  assert.equal(connectionIssue({ ...base, connected: true, lastCloseCode: 4401 }).id, 'conn-auth')
  assert.equal(connectionIssue({ ...base, connected: true, lastCloseCode: null }), null)
})

test('a drop after a good session is a calm warning, not a block', () => {
  const i = connectionIssue({ ...base, everConnected: true })
  assert.equal(i.id, 'conn-dropped')
  assert.equal(i.level, 'warn')
})

test('displayUrl strips tokens; helpers', () => {
  assert.equal(displayUrl('ws://h:1/ws?token=abc'), 'ws://h:1/ws')
  assert.ok(isLocalUrl('ws://127.0.0.1:7865/ws') && !isLocalUrl('ws://100.1.1.1:7865/ws'))
  assert.equal(secondsUntil(null), null)
  assert.equal(secondsUntil(1000, 5000), 0)
})

const modelsData = (over = {}) => ({
  roles: { fast: ['qwen3:4b-instruct', 'qwen2.5:7b'], agent: ['gpt-oss:20b', 'qwen2.5:7b'], vision: ['gemma4:12b'] },
  installed: ['qwen3:4b-instruct', 'gpt-oss:20b'], loaded: [], ok: true, ...over,
})

test('Ollama down is reported from /api/models ok:false', () => {
  const [i] = modelIssues(normalize(modelsData({ ok: false, error: 'refused' })))
  assert.equal(i.id, 'ollama-down')
  assert.equal(i.hint, 'ollama serve')
})

test('missing primary with no fallback blocks and names the pull command', () => {
  const [i] = modelIssues(normalize(modelsData({ installed: ['qwen3:4b-instruct'] })))
  assert.equal(i.id, 'model-missing')
  assert.match(i.body, /gpt-oss:20b \(agent\)/)
  assert.equal(i.hint, 'ollama pull gpt-oss:20b')
})

test('missing primary with an installed fallback is only an info note', () => {
  const out = modelIssues(normalize(modelsData({ installed: ['qwen3:4b-instruct', 'qwen2.5:7b'] })))
  assert.equal(out.length, 1)
  assert.equal(out[0].level, 'info')
  assert.match(out[0].title, /qwen2\.5:7b/)
  assert.equal(modelIssues(normalize(modelsData())).length, 0) // optional vision role is not nagged about
})

test('google: off is a dismissible FYI, expired is a warning, connected is silent', () => {
  assert.equal(googleIssue({ configured: false, authorized: false }).level, 'info')
  assert.equal(googleIssue({ configured: true, authorized: false }).id, 'google-expired')
  assert.equal(googleIssue({ configured: true, authorized: true }), null)
  assert.equal(googleIssue(null), null)
  assert.doesNotMatch(googleIssue({ configured: false }).body, /README|scripts\//)
})

test('voice notice only after repeated silent replies', () => {
  assert.equal(voiceIssue(1), null)
  assert.equal(voiceIssue(2).id, 'voice-off')
})

test('priority order, dismissal, and hub checks hidden while the hub is unreachable', () => {
  const m = normalize(modelsData({ installed: ['qwen3:4b-instruct'] }))
  const g = { configured: false, authorized: false }
  const all = healthIssues({ conn: { ...base, connected: true, lastCloseCode: null }, models: m, google: g, silentTurns: 3 })
  assert.deepEqual(all.map((i) => i.id), ['model-missing', 'google-off', 'voice-off'])
  const dismissed = healthIssues({ conn: { ...base, connected: true, lastCloseCode: null }, models: m, google: g, silentTurns: 3, dismissed: ['google-off', 'model-missing'] })
  assert.deepEqual(dismissed.map((i) => i.id), ['model-missing', 'voice-off'], 'blocking issues cannot be dismissed')
  const down = healthIssues({ conn: base, models: m, google: g, silentTurns: 3 })
  assert.deepEqual(down.map((i) => i.id), ['conn-down'])
})

test('dismissals persist through a storage shim and survive garbage', () => {
  const mem = new Map()
  const storage = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) }
  assert.deepEqual(loadDismissed(storage), [])
  saveDismissed(storage, ['a', 'b', 'a'])
  assert.deepEqual(loadDismissed(storage), ['a', 'b'])
  mem.set('iris.health.dismissed', '{not json')
  assert.deepEqual(loadDismissed(storage), [])
  assert.deepEqual(loadDismissed(undefined), [])
  assert.equal(CLOSE.AUTH, 4401)
})

test('connection copy names which link is down and gives a next step', async () => {
  const { hubUnreachable, nextStep } = await import('../src/lib/health.js')
  const local = connectionIssue(base)
  assert.match(local.title, /This device can’t reach the hub/)
  assert.match(local.body, /^Hub unreachable at ws:\/\/localhost:7865\/ws\./)
  assert.match(local.body, /Start IRIS’s hub on this computer/)
  const remote = connectionIssue({ ...base, url: 'ws://100.64.0.9:7865/ws' })
  assert.match(remote.body, /Hub unreachable at ws:\/\/100\.64\.0\.9:7865\/ws/)
  assert.match(remote.body, /Tailscale/)
  assert.match(remote.body, /pair this device again/)
  const dropped = connectionIssue({ ...base, everConnected: true, url: 'ws://100.64.0.9:7865/ws' })
  assert.match(dropped.title, /This device lost its connection to the hub/)
  assert.match(dropped.body, /Tailscale/)
  assert.match(hubUnreachable('ws://h:1/ws?token=SECRET').body, /^Hub unreachable at ws:\/\/h:1\/ws\./)
  assert.doesNotMatch(hubUnreachable('ws://h:1/ws?token=SECRET').body, /SECRET/)
  assert.ok(nextStep('not a url').length > 0)
})

import { isSecurityIssue, splitNotices, noticeSummary, loadSessionHidden, saveSessionHidden } from '../src/lib/health.js'

test('compact notices: pairing, hub-key and sign-in issues never fold; the rest summarize on one line', () => {
  const issues = [{ id: 'conn-auth', title: 'The hub did not recognize this device' }, { id: 'conn-hub-changed', title: 'x' }, { id: 'safe-mode', title: 's' }, { id: 'model-missing', title: 'Models missing' }, { id: 'google-off', title: 'Google not connected' }]
  const { keep, fold } = splitNotices(issues)
  assert.deepEqual(keep.map((i) => i.id), ['conn-auth', 'conn-hub-changed', 'safe-mode'])
  assert.deepEqual(fold.map((i) => i.id), ['model-missing', 'google-off'])
  assert.equal(noticeSummary(fold), '2 notices: Models missing, Google not connected')
  assert.equal(noticeSummary([fold[0]]), 'Models missing')
  assert.equal(noticeSummary([]), '')
  assert.equal(isSecurityIssue({ id: 'conn-origin' }), true)
  assert.equal(isSecurityIssue({ id: 'voice-off' }), false)
  assert.deepEqual(splitNotices(null), { keep: [], fold: [] })
})

test('compact notices: the session dismissal round-trips and survives junk', () => {
  const mem = new Map()
  const st = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) }
  saveSessionHidden(st, ['a', 'b', 'a'])
  assert.deepEqual(loadSessionHidden(st), ['a', 'b'])
  mem.set('iris.health.sessionHidden', '{oops')
  assert.deepEqual(loadSessionHidden(st), [])
  assert.deepEqual(loadSessionHidden(null), [])
})
