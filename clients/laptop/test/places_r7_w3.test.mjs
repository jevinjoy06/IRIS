// U14 + U15: Memory (what IRIS knows, Captured, Privacy), School (conditional) and Home (devices, health) are tabbed places.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { PLACES, groups, placeOf, presence, navEntries } from '../src/lib/nav.js'

const cc = fs.readFileSync(new URL('../src/components/CommandCenter.jsx', import.meta.url), 'utf8')
const place = (id) => PLACES.find((p) => p.id === id)

test('Memory merges what IRIS knows, Captured and Privacy as tabs; old ids still open the right tab', () => {
  assert.deepEqual(place('memory').tabs.map((t) => t.label), ['What IRIS knows', 'Captured', 'Privacy'])
  for (const v of ['memory', 'inbox', 'privacy']) assert.equal(placeOf(v).tab, v)
  const titles = navEntries({}).map((e) => e.label)
  assert.ok(titles.includes('Memory › Privacy') && titles.includes('Memory › Captured'))
})

test('Home and devices holds Devices and Health; School only exists with course data', () => {
  assert.deepEqual(place('home').tabs.map((t) => t.label), ['Devices', 'Health'])
  assert.deepEqual(place('school').tabs.map((t) => t.label), ['Assignments', 'Courses', 'Flashcards'])
  assert.equal(groups({}).more.some((p) => p.id === 'school'), false)
  assert.equal(groups({ hasCourses: true }).more.some((p) => p.id === 'school'), true)
  assert.equal(presence({ courses: { courses: [] }, assignments: [], cards: { drafts: [], decks: [] } }).hasCourses, false)
  assert.equal(presence({ cards: { decks: [{}] } }).hasCourses, true)
})

test('place tabs are keyboard-navigable: arrows, Home and End, roving tabindex, a tabpanel that names its tab', () => {
  assert.match(cc, /ArrowRight/)
  assert.match(cc, /ArrowLeft/)
  assert.match(cc, /'Home'/)
  assert.match(cc, /'End'/)
  assert.match(cc, /tabIndex=\{view === t\.view \? 0 : -1\}/)
  assert.match(cc, /role: 'tabpanel'/)
  assert.match(cc, /aria-labelledby': `place-tab-\$\{view\}`/)
})

test('Memory tab bodies keep their own destructive confirms (wipe is typed)', () => {
  const priv = fs.readFileSync(new URL('../src/views/PrivacyView.jsx', import.meta.url), 'utf8')
  assert.match(priv, /Type the confirmation phrase/)
})
