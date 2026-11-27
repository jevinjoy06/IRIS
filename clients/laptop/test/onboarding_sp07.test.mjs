// SP-07 / R4-02c / R4-01c wizard logic: disk precheck, tier card, health gate, find-hub state machine, devices step.
import test from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const S = require('../electron/onboarding-steps.js')

const hw = (over = {}) => ({
  tier: 'T2', detected: { gpu: { name: 'NVIDIA RTX 3060', vram_gb: 12 }, ram_gb: 32 },
  info: { label: 'Standard' },
  tiers: {
    T1: { label: 'Full', note: 'Everything works.', benchmarked: true, downloads: [{ model: 'gpt-oss:20b', gb: 13 }], total_gb: 23.6 },
    T2: { label: 'Standard', note: 'Smaller models.', benchmarked: false, downloads: [{ model: 'qwen2.5:7b', gb: 4.7 }], total_gb: 12.4 },
    T3: { label: 'Light', note: 'One small model.', benchmarked: false, downloads: [], total_gb: 2.5 },
    T4: { label: 'CPU', note: 'Slow.', benchmarked: false, downloads: [], total_gb: 2.5 },
  },
  ...over,
})

test('disk precheck blocks with a plain message and never blocks when unreadable', () => {
  assert.equal(S.diskCheck(100, 30).ok, true)
  const low = S.diskCheck(8.4, 30)
  assert.equal(low.ok, false)
  assert.match(low.message, /30 GB free/)
  assert.match(low.message, /8\.4 GB/)
  assert.equal(S.diskCheck(null, 30).ok, true)
  assert.equal(S.diskCheck(NaN, 30).ok, true)
})

test('tier card: honest notes, unbenchmarked flag, override above the hardware warns', () => {
  const c = S.tierCard(hw())
  assert.equal(c.tier, 'T2')
  assert.equal(c.unbenchmarked, true)
  assert.match(c.machine, /RTX 3060, 12 GB/)
  assert.equal(c.warning, '')
  const up = S.tierCard(hw(), 'T1')
  assert.equal(up.tier, 'T1')
  assert.match(up.warning, /more than this PC/)
  assert.equal(up.unbenchmarked, false)
  assert.equal(S.tierCard(hw(), 'T4').warning, '')
  assert.equal(S.tierCard(hw({ tier: 'unsupported' }), 'T4').warning.length > 0, true)
  assert.equal(S.tierCard(null), null)
  assert.match(S.tierCard(hw({ detected: { gpu: null } })).machine, /no usable graphics card/)
})

test('health gate: FAIL blocks Finish, WARN and INFO do not; grouped as Runtime/Ollama/Network/Security/Connectors', () => {
  const cl = (status) => ({ steps: { system: [{ name: 'Python', status: 'PASS', detail: '3.13' }], models: [{ name: 'Ollama', status, detail: 'x', hint: 'start it' }], privacy: [{ name: 'Config', status: 'WARN', detail: 'y' }], connectors: [{ name: 'Google', status: 'INFO', detail: 'off' }] } })
  const bad = S.healthGate(cl('FAIL'))
  assert.equal(bad.ok, false)
  assert.deepEqual(bad.blocking.map((b) => [b.group, b.name, b.hint]), [['Ollama and models', 'Ollama', 'start it']])
  assert.deepEqual(bad.groups.map((g) => g.label), ['Runtime', 'Ollama and models', 'Security', 'Connectors'])
  assert.equal(S.healthGate(cl('PASS')).ok, true)
  assert.equal(S.healthGate(null).ok, true)
})

test('devices step: the three Tailscale states, override, and unreadable', () => {
  assert.equal(S.devicesView({ tailscale: 'missing' }).button, 'Get Tailscale')
  assert.equal(S.devicesView({ tailscale: 'missing' }).canToggle, false)
  assert.match(S.devicesView({ tailscale: 'signed_out' }).text, /Sign in to Tailscale/)
  const on = S.devicesView({ tailscale: 'connected', mode: 'tailscale', display_name: 'IRIS on DESK' })
  assert.deepEqual([on.canToggle, on.on], [true, true])
  assert.match(on.text, /IRIS on DESK/)
  assert.equal(S.devicesView({ tailscale: 'connected', mode: 'off' }).on, false)
  assert.equal(S.devicesView({ host_override: true, tailscale: 'connected' }).canToggle, false)
  assert.equal(S.devicesView(null).canToggle, false)
})

test('find my hub: the code cannot be submitted before the safety words are confirmed', () => {
  const F = S.findhub
  const hubs = [{ name: 'IRIS on DESK', words: ['kipuze', 'maridi'], fingerprint: 'AAAA-BBBB-CCCC', url: 'ws://100.101.102.120:7865/ws' }, { name: 'Other', words: ['x', 'y'], fingerprint: 'DDDD-EEEE-FFFF', url: 'ws://100.101.102.130:7865/ws' }]
  let st = F.found(F.init(), { tailscale: 'connected', hubs })
  assert.equal(st.picked, null)
  assert.equal(F.args(st, 'BCDF-GHJK'), null) // nothing picked
  st = F.pick(st, 0)
  assert.equal(st.phase, 'code') // no words yet: they need the code
  assert.equal(st.sasWords, null)
  assert.equal(F.args(st, 'BCDF-GHJK'), null) // picked but words not confirmed: no redeem
  assert.equal(F.confirmWords(st, true), st) // nothing to confirm before words were shown
  const SIX = ['alpha', 'bravo', 'candy', 'delta', 'eagle', 'fable']
  assert.equal(F.showWords(st, ['four', 'words', 'only', 'here']).sasWords, null) // exactly six
  st = F.showWords(st, SIX)
  assert.equal(st.phase, 'words')
  st = F.confirmWords(st, false)
  assert.deepEqual([st.picked, st.wordsOk], [null, false]) // "No, stop"
  st = F.confirmWords(F.showWords(F.pick(st, 0), SIX), true)
  assert.equal(st.phase, 'ready')
  assert.equal(F.args(st, 'bcdfg'), null) // short
  assert.equal(F.args(st, 'BCDF-GHJA'), null) // a vowel: not a pairing code
  assert.deepEqual(F.args(st, ' bcdf ghjk '), { hubUrl: 'ws://100.101.102.120:7865/ws', code: 'BCDFGHJK', confirmedWords: SIX, insecure: false })
  const other = F.pick(st, 1) // picking a different hub resets the confirmation
  assert.equal(other.wordsOk, false)
  assert.equal(F.args(other, 'BCDFGHJK'), null)
})

test('find my hub: a single hub is pre-selected (words still need confirming); none found shows the empty list', () => {
  const F = S.findhub
  const one = F.found(F.init(), { tailscale: 'connected', hubs: [{ url: 'ws://127.0.0.1:7865/ws', fingerprint: 'A', words: ['a', 'b'] }] })
  assert.equal(one.picked, 0)
  assert.equal(one.phase, 'code')
  assert.equal(one.wordsOk, false)
  assert.equal(F.args(one, 'BCDFGHJK'), null)
  const none = F.found(F.init(), { tailscale: 'missing', hubs: [] })
  assert.deepEqual([none.hubs.length, none.tailscale, none.picked], [0, 'missing', null])
  assert.equal(F.found(F.init(), null).hubs.length, 0)
  assert.equal(F.found(F.init(), { hubs: Array.from({ length: 20 }, () => ({})) }).hubs.length, 8)
})

test('code typing helper groups like BCDF-GHJK and accepts a paste', () => {
  assert.equal(S.findhub.formatCode('bcdfghjk'), 'BCDF-GHJK')
  assert.equal(S.findhub.formatCode('bc-df gh'), 'BCDF-GH')
  assert.equal(S.findhub.formatCode('bcdfghjkxyz'), 'BCDF-GHJK')
  assert.equal(S.findhub.cleanCode('BCDF-GHJK'), 'BCDFGHJK')
})

test('goTo moves within the flow only', () => {
  const s = S.chooseRole(S.fresh(), 'remote')
  assert.equal(S.goTo(s, 'pairing').step, 'pairing')
  assert.equal(S.goTo(s, 'runtime').step, 'findhub')
  assert.equal(S.goTo(S.fresh(), 'pairing').step, 'role')
  assert.equal(S.next(S.goTo(s, 'pairing')).step, 'connectors')
  assert.equal(S.back(S.goTo(s, 'pairing')).step, 'findhub')
})
