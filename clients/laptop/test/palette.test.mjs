import test from 'node:test'
import assert from 'node:assert/strict'
import { score, rank, navItems, taskItems, conversationItems, factItems, settingItems, isTestSession } from '../src/lib/palette.js'

const NAV = [['tasks', 'Tasks'], ['memory', 'Memory'], ['settings', 'Settings']]

test('score: prefix > word start > substring > keyword > subsequence; all tokens must match', () => {
  const it = { title: 'Quiet mode', keywords: 'mute notifications', group: 'Settings' }
  const p = score('quiet', it)
  const w = score('mode', it)
  const sub = score('uiet', it)
  const kw = score('mute', it)
  const seq = score('qmd', it)
  assert.ok(p > w && w > sub && sub > kw && kw > seq && seq >= 0)
  assert.equal(score('quiet zzz', it), -1)
  assert.ok(score('quiet mode', it) > 0)
  assert.equal(score('', it), 0)
  assert.equal(score('qm', it), -1, 'two-letter subsequences do not match (too noisy)')
})

test('score ignores case and diacritics', () => {
  assert.ok(score('CAFE', { title: 'Café plans' }) > 0)
})

test('rank: empty query shows navigation and actions only', () => {
  const items = [...navItems(NAV), { id: 'a', group: 'Actions', title: 'New conversation', run: () => {} }, ...taskItems([{ id: 1, title: 'x', status: 'done' }])]
  const out = rank('', items)
  assert.deepEqual(out.map((o) => o.group), ['Go to', 'Go to', 'Go to', 'Actions'])
})

test('rank: groups ordered, per-group cap, best first', () => {
  const tasks = taskItems(Array.from({ length: 20 }, (_, i) => ({ id: i, title: `budget task ${i}`, status: 'done' })))
  const out = rank('budget', [...tasks, ...navItems(NAV)], { perGroup: 3 })
  assert.equal(out.length, 3)
  assert.ok(out.every((o) => o.group === 'Tasks'))
  const mixed = rank('t', [...taskItems([{ id: 1, title: 'Test run', status: 'done' }]), ...navItems(NAV)])
  assert.equal(mixed[0].group, 'Go to', 'Go to sorts before Tasks')
})

test('builders tolerate odd data', () => {
  assert.equal(conversationItems([{ session_id: 's', label: '' , first_message: 'hello' }])[0].title, 'hello')
  assert.equal(conversationItems([{ session_id: 's' }])[0].title, 'Untitled conversation')
  assert.equal(factItems([{ id: 1, content: null }])[0].title, '(empty note)')
  assert.ok(settingItems().length >= 5)
  assert.equal(taskItems(null).length, 0)
})

test('isTestSession matches LIVE-TEST labels only', () => {
  assert.equal(isTestSession({ label: 'LIVE-TEST abc' }), true)
  assert.equal(isTestSession({ label: 'live-test' }), true)
  assert.equal(isTestSession({ label: 'My LIVE-TEST notes' }), false)
  assert.equal(isTestSession({}), false)
})
