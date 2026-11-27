import test from 'node:test'
import assert from 'node:assert/strict'
import { loadPins, savePins, togglePin, listConversations, visibleTurns, toMarkdown, toJson, safeFilename, promptBefore, titleOf } from '../src/lib/convo.js'

const mem = () => {
  const m = new Map()
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v) }
}

test('pins round-trip, survive corrupt storage, toggle', () => {
  const st = mem()
  assert.deepEqual(loadPins(st), [])
  savePins(st, ['a', 'b'])
  assert.deepEqual(loadPins(st), ['a', 'b'])
  st.setItem('iris.pins', '{nope')
  assert.deepEqual(loadPins(st), [])
  st.setItem('iris.pins', JSON.stringify(['a', 5, null]))
  assert.deepEqual(loadPins(st), ['a'])
  assert.deepEqual(togglePin(['a'], 'b'), ['b', 'a'])
  assert.deepEqual(togglePin(['a', 'b'], 'a'), ['b'])
  assert.deepEqual(loadPins(null), [])
})

test('listConversations: search then pinned first', () => {
  const items = [
    { session_id: '1', label: 'Budget deck', devices: ['laptop'] },
    { session_id: '2', label: 'Weekend trip', first_message: 'Where to go?', devices: ['phone'] },
    { session_id: '3', label: '', first_message: 'budget again' },
  ]
  assert.equal(listConversations(items, { q: 'budget' }).rest.length, 2)
  assert.equal(listConversations(items, { q: 'PHONE' }).rest[0].session_id, '2')
  const { pinned, rest } = listConversations(items, { pins: ['2', 'gone'] })
  assert.deepEqual(pinned.map((c) => c.session_id), ['2'])
  assert.deepEqual(rest.map((c) => c.session_id), ['1', '3'])
  assert.equal(listConversations(null).rest.length, 0)
  assert.equal(titleOf({}), 'Untitled conversation')
})

test('export drops tool turns and renders markdown and json', () => {
  const turns = [
    { role: 'user', content: 'hi', device: 'laptop', created_at: '2026-11-19T10:00:00Z' },
    { role: 'assistant', content: '', tool_name: 'search' },
    { role: 'tool', content: 'x' },
    { role: 'assistant', content: 'hello **there**' },
  ]
  assert.equal(visibleTurns(turns).length, 2)
  const md = toMarkdown('Title\nwith newline', turns)
  assert.ok(md.startsWith('# Title with newline\n'))
  assert.ok(md.includes('**You (laptop)**'))
  assert.ok(md.includes('**IRIS**'))
  const js = JSON.parse(toJson({ session_id: 's' }, turns))
  assert.equal(js.turns.length, 2)
  assert.equal(js.session_id, 's')
  assert.equal(visibleTurns(null).length, 0)
})

test('safeFilename and promptBefore', () => {
  assert.equal(safeFilename('Budget: deck / Q3!', 'md'), 'budget-deck-q3.md')
  assert.equal(safeFilename('日本語', 'md'), 'conversation.md')
  const th = [{ role: 'user', text: 'a' }, { role: 'assistant', text: 'b' }, { role: 'assistant', text: 'c' }]
  assert.equal(promptBefore(th, 2), 'a')
  assert.equal(promptBefore(th, 0), null)
})
