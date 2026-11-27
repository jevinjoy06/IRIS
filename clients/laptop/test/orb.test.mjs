// r7 U10: orb presentation table, rest/night/reduced-motion rules, and the one-card Ambient slot.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ORB_STATES, HUES, orbPresentation, inQuietHours, isNight, ambientSlot, moreLine, REST_AFTER_MS, FAIL_FLASH_MS } from '../src/lib/orb.js'

const lum = ([r, g, b]) => {
  const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
}
const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05) }

test('state table: hue, spin period, label per r7 section 4', () => {
  const t = (s) => orbPresentation(s)
  assert.deepEqual([t('idle').hue, t('idle').label, t('idle').spinS], ['blue', 'Ready', 60])
  assert.deepEqual([t('listening').hue, t('listening').label, t('listening').spinS], ['mint', 'Listening', 40])
  assert.deepEqual([t('thinking').hue, t('thinking').label, t('thinking').spinS], ['ice', 'Thinking', 14])
  assert.deepEqual([t('acting').hue, t('acting').label, t('acting').spinS], ['ice', 'Working on it', 6])
  assert.deepEqual([t('speaking').hue, t('speaking').label, t('speaking').spinS], ['blue', 'Speaking', 30])
  assert.deepEqual([t('attention').hue, t('attention').label, t('attention').spinS], ['amber', 'Needs you', 90])
  assert.deepEqual([t('disconnected').hue, t('disconnected').label, t('disconnected').spinS], ['grey', "Can't reach your hub", 0])
  assert.deepEqual([t('failed').hue, t('failed').label], ['red', 'Something went wrong'])
  assert.equal(t('nonsense').state, 'idle')
})

test('every state has a hue that exists and a plain label (no jargon, no emoji)', () => {
  for (const [k, v] of Object.entries(ORB_STATES)) {
    assert.ok(HUES[v.hue], k)
    assert.match(v.label, /^[A-Za-z' ]+$/, k)
  }
})

test('light draws the dark hue variant: every light hue is AA against the light page', () => {
  const page = [245, 246, 250]
  for (const [name, h] of Object.entries(HUES)) assert.ok(ratio(h.light, page) >= 4.5, `${name} light ${ratio(h.light, page).toFixed(2)}`)
  assert.deepEqual(orbPresentation('attention', { light: true }).rgb, [138, 90, 0])
  assert.deepEqual(orbPresentation('attention').rgb, [242, 184, 75])
})

test('rest stops breathing only; night dims to 50 percent and stills everything but Listening', () => {
  assert.equal(orbPresentation('idle').breathe, true)
  assert.equal(orbPresentation('idle', { rest: true }).breathe, false)
  const night = orbPresentation('thinking', { night: true })
  assert.equal(night.opacity, 0.5)
  assert.equal(night.spinS, 0)
  assert.equal(night.still, true)
  const nl = orbPresentation('listening', { night: true })
  assert.equal(nl.spinS, 40)
  assert.equal(nl.still, false)
  assert.equal(orbPresentation('disconnected').opacity, 0.45)
  assert.equal(REST_AFTER_MS, 60000)
  assert.equal(FAIL_FLASH_MS, 2000)
})

test('reduced motion: no spin, no breathe, no level, no grow; listening and speaking get a heavier rim', () => {
  for (const s of Object.keys(ORB_STATES)) {
    const p = orbPresentation(s, { reduced: true })
    assert.equal(p.spinS, 0, s)
    assert.equal(p.breathe, false, s)
    assert.equal(p.level, false, s)
    assert.equal(p.grow, 0, s)
    assert.equal(p.still, true, s)
  }
  assert.ok(orbPresentation('listening', { reduced: true }).rim > 0)
  assert.ok(orbPresentation('speaking', { reduced: true }).rim > 0)
  assert.equal(orbPresentation('idle', { reduced: true }).rim, 0)
  // Without reduced motion the orb grows 6 percent the moment it hears you.
  assert.equal(orbPresentation('listening').grow, 0.06)
  assert.equal(orbPresentation('listening').fps, 60)
  assert.equal(orbPresentation('idle').fps, 30)
})

test('quiet hours wrap midnight; junk is not night', () => {
  const at = (h, m = 0) => new Date(2026, 10, 20, h, m)
  assert.equal(inQuietHours('23:00-07:00', at(23, 30)), true)
  assert.equal(inQuietHours('23:00-07:00', at(2)), true)
  assert.equal(inQuietHours('23:00-07:00', at(7)), false)
  assert.equal(inQuietHours('23:00-07:00', at(12)), false)
  assert.equal(inQuietHours('09:00-17:00', at(12)), true)
  for (const bad of ['', 'x', '25:00-07:00', '10:00-10:00', null, undefined, 5]) assert.equal(inQuietHours(bad, at(3)), false, String(bad))
  assert.equal(isNight({ quiet: true }, at(12)), true)
  assert.equal(isNight({ quiet: false, quiet_hours: '23:00-07:00' }, at(1)), true)
  assert.equal(isNight(null), false)
})

test('Ambient never shows more than one card; the rest are counted, capped at 99+', () => {
  const c = (n) => Array.from({ length: n }, (_, i) => ({ requestId: `r${i}` }))
  assert.deepEqual(ambientSlot({}), { kind: null, index: 0, more: 0, updates: 0, urgent: 0, decision: false })
  assert.deepEqual(ambientSlot({ confirmations: c(1) }), { kind: 'confirm', index: 0, more: 0, updates: 0, urgent: 0, decision: true })
  assert.equal(ambientSlot({ confirmations: c(5) }).more, 4)
  assert.equal(ambientSlot({ confirmations: c(30), deviceRequests: [{ user_code: 'A' }] }).more, 30)
  assert.equal(ambientSlot({ deviceRequests: [{ user_code: 'A' }, { user_code: 'B' }] }).kind, 'device')
  // A proactive card only takes the slot when no decision is waiting.
  assert.equal(ambientSlot({ confirmations: c(1), cards: [{ id: 1 }, { id: 2 }] }).kind, 'confirm')
  assert.equal(ambientSlot({ cards: [{ id: 1 }, { id: 2 }] }).kind, 'proactive')
  assert.equal(moreLine(0), '')
  assert.equal(moreLine(1), '1 more thing needs you')
  assert.equal(moreLine(4), '4 more things need you')
  assert.equal(moreLine(250), '99+ more things need you')
})

test('OrbHero honours reduced motion, hidden windows and the fps cap; Ambient renders one slot', () => {
  const orb = readFileSync(new URL('../src/components/OrbHero.jsx', import.meta.url), 'utf8')
  assert.match(orb, /prefers-reduced-motion: reduce/)
  assert.match(orb, /visibilitychange/)
  assert.match(orb, /pres\.fps/)
  assert.doesNotMatch(orb, /#0b0d13/)
  const css = readFileSync(new URL('../src/index.css', import.meta.url), 'utf8')
  assert.doesNotMatch(css, /#0b0d13/)
  const amb = readFileSync(new URL('../src/components/Ambient.jsx', import.meta.url), 'utf8')
  assert.doesNotMatch(amb, /confirmations\.map/, 'Ambient must not stack approval cards')
  assert.doesNotMatch(amb, /cards\.map/)
})
