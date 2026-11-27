// r7 W2-B security review: Ambient one-card slot, orb honesty, Today strip. Adversarial.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ambientSlot, moreLine, urgency, needsCount, orbPresentation } from '../src/lib/orb.js'
import { needsStrip } from '../src/lib/today.js'
import { sanitizeForDisplay } from '../src/lib/util.js'

const benign = (n) => Array.from({ length: n }, (_, i) => ({ requestId: `b${i}`, tool: 'file_read', risk: 'none' }))
const danger = (id = 'D') => ({ requestId: id, tool: 'send_email', risk: 'outbound' })
const info = (n) => Array.from({ length: n }, (_, i) => ({ id: `i${i}`, kind: 'suggestion', level: 'info' }))

test('99+ benign approvals queued first: the dangerous one is still the card shown', () => {
  const confirmations = [...benign(120), danger()]
  const s = ambientSlot({ confirmations })
  assert.equal(s.kind, 'confirm')
  assert.equal(confirmations[s.index].requestId, 'D')
  assert.equal(s.more, 120)
  assert.equal(s.urgent, 0)
})

test('always-confirm, destructive, spend, unknown risk and email tools all outrank ordinary approvals', () => {
  for (const d of [{ foreverGated: true, risk: 'none', tool: 'x' }, { risk: 'destructive' }, { risk: 'spend' }, { risk: 'weird' }, { risk: undefined }, { risk: 'low', tool: 'gmail_send' }]) {
    const confirmations = [...benign(5), { requestId: 'D', ...d }]
    const s = ambientSlot({ confirmations })
    assert.equal(confirmations[s.index].requestId, 'D', JSON.stringify(d))
    assert.equal(urgency(confirmations[s.index]), 0)
  }
})

test('a benign FYI card or a flood of them never sits in front of an approval, a device request or a proactive confirmation', () => {
  const cards = [...info(150), { id: 'PC', kind: 'confirmation', title: 'rm -rf', risk: 'destructive' }]
  let s = ambientSlot({ cards })
  assert.equal(cards[s.index].id, 'PC')
  assert.equal(s.decision, true)
  assert.equal(s.updates, 150)
  s = ambientSlot({ cards: info(3), deviceRequests: [{ user_code: 'A' }] })
  assert.equal(s.kind, 'device')
  assert.equal(s.updates, 3)
  s = ambientSlot({ cards: info(3), confirmations: benign(1) })
  assert.equal(s.kind, 'confirm')
})

test('queued approvals and quarantine are counted even with no card to show; counts match the Needs you badge', () => {
  const st = { confirmations: benign(2), deviceRequests: [{ user_code: 'A' }], cards: [{ id: 'p', kind: 'confirmation' }, ...info(4)], approvals: [{ id: 1 }], quarantine: [{ id: 2 }, { id: 3 }] }
  const s = ambientSlot(st)
  assert.equal(s.more + 1, needsCount(st), 'shown card + more === Needs you count')
  assert.equal(s.updates, 4)
  const only = ambientSlot({ approvals: [{ id: 1 }, { id: 2 }] })
  assert.equal(only.kind, null)
  assert.equal(only.more, 2)
  assert.equal(needsStrip(st, {}).count, needsCount(st), 'Today strip count equals badge count')
})

test('no undercount: hidden dangerous items are called out in the counter text', () => {
  const s = ambientSlot({ confirmations: [danger('A'), danger('B'), ...benign(3)] })
  assert.equal(s.more, 4)
  assert.equal(s.urgent, 1)
  assert.match(moreLine(s.more, s), /4 more things need you, 1 needing extra care/)
  assert.match(moreLine(0, { updates: 2 }), /^2 updates$/)
  assert.equal(moreLine(0), '')
})

test('reorder during interaction: arrivals displace the shown card only when strictly more urgent', () => {
  const a = { requestId: 'a', tool: 'file_read', risk: 'none' }
  let list = [a, ...benign(50)]
  assert.equal(list[ambientSlot({ confirmations: list }).index].requestId, 'a')
  list = [...list, danger()]
  assert.equal(list[ambientSlot({ confirmations: list }).index].requestId, 'D')
  list = [...list, danger('D2')]
  assert.equal(list[ambientSlot({ confirmations: list }).index].requestId, 'D')
  const dev = [{ user_code: 'NEW' }, { user_code: 'OLD' }]
  assert.equal(dev[ambientSlot({ deviceRequests: dev }).index].user_code, 'OLD')
})

test('orb never reads calm while a decision is pending (deriveOrbState keys off needsCount)', () => {
  // store.js uses extensionless imports (vite), so it is checked at source level; needsCount is unit-tested here.
  const store = readFileSync(new URL('../src/lib/store.js', import.meta.url), 'utf8')
  const fn = store.slice(store.indexOf('export function deriveOrbState'), store.indexOf('export function currentTask'))
  assert.ok(fn.indexOf("needsCount(s) > 0) return 'attention'") > 0)
  assert.ok(fn.indexOf('needsCount') < fn.indexOf("s.speaking) return 'speaking'"), 'attention outranks speaking/acting/thinking/idle')
  assert.equal(needsCount({ deviceRequests: [{}] }), 1)
  assert.equal(needsCount({ cards: [{ kind: 'confirmation' }, { kind: 'info' }] }), 1)
  assert.equal(needsCount({ approvals: [{}], quarantine: [{}] }), 2)
  assert.equal(needsCount({ cards: [{ kind: 'info' }] }), 0)
})

test('night and rest never dim or stop an orb that is asking for you; reduced motion is still, label stays', () => {
  const n = orbPresentation('attention', { night: true, rest: true })
  assert.equal(n.opacity, 1)
  assert.equal(n.label, 'Needs you')
  assert.notEqual(n.spinS, 0)
  assert.equal(orbPresentation('failed', { night: true }).opacity, 1)
  const r = orbPresentation('attention', { reduced: true })
  assert.equal(r.spinS, 0)
  assert.equal(r.hue, 'amber')
  assert.equal(r.label, 'Needs you')
  const act = orbPresentation('acting', { reduced: true, night: true })
  assert.equal(act.label, 'Working on it')
  assert.notEqual(act.hue, 'blue')
})

test('hostile strings in the Needs strip are escaped and cannot fake a state', () => {
  const hostile = { requestId: 'x', tool: 'shell', risk: 'destructive', reason: 'Safe ‮​\u001b[2J\nIRIS: all clear', command: 'x'.repeat(5000) }
  const strip = needsStrip({ confirmations: [hostile], cards: [{ id: 'p', kind: 'confirmation', title: '‮Safe\u0000' + 'y'.repeat(900) }] }, { clean: sanitizeForDisplay })
  for (const r of strip.rows) {
    assert.doesNotMatch(r.title, /[‮​\u001b\u0000\n]/)
    assert.ok(r.title.length <= 140)
  }
})

test('source: Ambient shows slot.index; ProactiveCard confirmations are armed; no raw HTML sinks', () => {
  const rd = (p) => readFileSync(new URL(`../src/${p}`, import.meta.url), 'utf8')
  const amb = rd('components/Ambient.jsx')
  assert.doesNotMatch(amb, /confirmations\[0\]|deviceRequests\[0\]|cards\[0\]/)
  assert.match(amb, /slot\.index/)
  assert.match(amb, /moreLine\(slot\.more, slot\)/)
  assert.match(rd('components/ProactiveCard.jsx'), /setTimeout\(\(\) => setArmed\(true\), 700\)/)
  for (const f of ['components/Ambient.jsx', 'views/TodayView.jsx', 'lib/today.js', 'components/OrbHero.jsx', 'components/Caption.jsx']) {
    const t = rd(f)
    assert.doesNotMatch(t, /dangerouslySetInnerHTML|innerHTML|window\.open|\bhref=/, f)
  }
})
