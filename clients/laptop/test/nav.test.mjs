import test from 'node:test'
import assert from 'node:assert/strict'
import { PLACES, OLD_VIEW_IDS, groups, isVisible, placeOf, normalizeView, navEntries, paletteItems, presence, waitingLine } from '../src/lib/nav.js'
import fs from 'node:fs'

const ids = (l) => l.map((p) => p.id)

test('six daily places, a pinned Settings entry, and a short More; no empty shells by default', () => {
  const g = groups({})
  assert.deepEqual(ids(g.primary), ['today', 'ask', 'needs', 'tasks', 'memory', 'connections'])
  assert.deepEqual(ids(g.more), ['scheduled', 'home', 'live', 'permissions'], 'School and Mail appear only with content')
  assert.deepEqual(ids(g.advanced), [], 'Advanced (hub admin, Labs) hidden without a grant')
  assert.deepEqual(ids(g.bottom), ['settings'])
})

test('visibility: admin shows Hub under Advanced, course data shows School, a mail account shows Mail', () => {
  assert.deepEqual(ids(groups({ admin: true }).advanced), ['hub-health', 'hub-models'])
  assert.ok(ids(groups({ hasCourses: true }).more).includes('school'))
  assert.ok(ids(groups({ hasMail: true }).more).includes('mail'))
  assert.equal(groups({ admin: true, isHub: true }).hubLabel, 'Hub · this PC')
  assert.equal(groups({ admin: true, isHub: false }).hubLabel, 'Hub (remote)')
})

test('presence reads probe bodies; empty bodies hide the gated places', () => {
  assert.deepEqual(presence({}), { hasCourses: false, hasMail: false })
  assert.equal(presence({ courses: { courses: [{ id: 1 }] } }).hasCourses, true)
  assert.equal(presence({ assignments: [] , cards: { drafts: [] } }).hasCourses, false)
  assert.equal(presence({ mailBuckets: 3 }).hasMail, true)
})

test('every old view id lands in exactly one place and keeps working', () => {
  const want = { goals: 'tasks', proactive: 'today', inbox: 'memory', log: 'hub-models', system: 'hub-health', privacy: 'memory', cards: 'school', courses: 'school', assignments: 'school', scenes: 'scheduled', skills: 'scheduled', conversations: 'ask', devices: 'home', health: 'home', models: 'hub-models', about: 'settings', needs: 'needs' }
  for (const id of OLD_VIEW_IDS) assert.ok(placeOf(id).place, id)
  for (const [view, place] of Object.entries(want)) assert.equal(placeOf(view).place.id, place, view)
  assert.equal(normalizeView('nonsense'), 'today')
  assert.equal(normalizeView('goals'), 'goals')
})

test('every tab view is a real view id and tabs have unique labels per place', () => {
  for (const p of PLACES) {
    for (const t of p.tabs || []) { assert.ok(OLD_VIEW_IDS.includes(t.view), `${p.id}:${t.view}`) }
    const labels = (p.tabs || []).map((t) => t.label)
    assert.equal(new Set(labels).size, labels.length)
  }
})

test('no two places share an icon and every icon exists in Icon.jsx', () => {
  const icons = PLACES.map((p) => p.icon)
  assert.equal(new Set(icons).size, icons.length, 'duplicate icon')
  const src = fs.readFileSync(new URL('../src/components/Icon.jsx', import.meta.url), 'utf8')
  for (const i of icons) assert.match(src, new RegExp(`\\n\\s+${i}:`), `icon ${i} missing`)
})

test('palette: every place and tab is a result and old names are kept as aliases', () => {
  const items = paletteItems({ admin: true, hasCourses: true, hasMail: true })
  const find = (t) => items.find((i) => i.title === t)
  assert.ok(find('Needs you') && find('Scheduled') && find('Home & devices') && find('Permissions'))
  for (const old of ['proactive', 'goals', 'log', 'system', 'cards', 'inbox']) {
    assert.ok(items.some((i) => (i.keywords + ' ' + i.run.view).split(/\s+/).includes(old)), `old name ${old} still findable`)
  }
  assert.equal(navEntries({}).find((e) => e.id === 'permissions').scrollTo, 'Autonomy')
})

test('the only filled badge is Needs you (plain counts elsewhere)', () => {
  const src = fs.readFileSync(new URL('../src/components/CommandCenter.jsx', import.meta.url), 'utf8')
  assert.equal((src.match(/bg-attn px-1\.5/g) || []).length, 1)
})

test('approval bar line: first reason, never raw JSON; worst-case text is capped; 30 pending stays one line', () => {
  assert.equal(waitingLine([], []), null)
  const w = waitingLine([{ reason: 'This sends an email as you.', command: '{"tool":"send_email"}' }], [])
  assert.equal(w.what, 'This sends an email as you.')
  assert.equal(w.count, 1)
  const many = Array.from({ length: 30 }, (_, i) => ({ reason: 'x'.repeat(300) + i }))
  const m = waitingLine(many, [{}])
  assert.equal(m.count, 31)
  assert.ok(m.what.length <= 90)
  assert.equal(waitingLine([{ kind: 'plan', reason: 'r' }], []).what, 'A plan to approve')
  assert.equal(waitingLine([], [{}]).what, 'A device wants to connect')
  assert.equal(waitingLine([{}], []).what, 'A decision')
})

test('isVisible gates', () => {
  const hub = PLACES.find((p) => p.id === 'hub-health')
  assert.equal(isVisible(hub, {}), false)
  assert.equal(isVisible(hub, { admin: true }), true)
})
