import test from 'node:test'
import assert from 'node:assert/strict'
import { keyToChunk, applyChunk } from '../src/lib/keybuffer.js'

const key = (k, extra = {}) => ({ key: k, ...extra })
const body = { tagName: 'BODY' }

test('plain printable keys open the box with that character', () => {
  assert.deepEqual(keyToChunk(key('D'), body), { kind: 'open', text: 'D' })
  assert.deepEqual(keyToChunk(key('é'), null), { kind: 'open', text: 'é' })
})

test('"/" opens with nothing typed; Esc, arrows, Enter and a lone space are not captured', () => {
  assert.deepEqual(keyToChunk(key('/'), body), { kind: 'open', text: '' })
  for (const k of [' ', 'Escape', 'Enter', 'ArrowUp', 'Shift', 'Tab']) assert.equal(keyToChunk(key(k), body), null, k)
})

test('a space is captured once the box is open but not yet focused', () => {
  assert.deepEqual(keyToChunk(key(' '), body, true), { kind: 'open', text: ' ' })
})

test('modifier shortcuts are left alone (Ctrl+Space, Ctrl+C, Alt, Meta)', () => {
  assert.equal(keyToChunk(key(' ', { ctrlKey: true }), body, true), null)
  assert.equal(keyToChunk(key('c', { ctrlKey: true }), body), null)
  assert.equal(keyToChunk(key('a', { altKey: true }), body), null)
  assert.equal(keyToChunk(key('a', { metaKey: true }), body), null)
})

test('keys are not stolen from other focused fields', () => {
  for (const tagName of ['INPUT', 'TEXTAREA', 'SELECT']) assert.equal(keyToChunk(key('a'), { tagName }), null, tagName)
  assert.equal(keyToChunk(key('a'), { tagName: 'DIV', isContentEditable: true }), null)
})

test('IME composition is never intercepted', () => {
  assert.equal(keyToChunk(key('a', { isComposing: true }), body), null)
  assert.equal(keyToChunk(key('Process', { keyCode: 229 }), body), null)
  assert.equal(keyToChunk(key('a', { keyCode: 229 }), body), null)
})

test('already-handled events are skipped', () => {
  assert.equal(keyToChunk(key('a', { defaultPrevented: true }), body), null)
})

test('BUG-16: a burst of keys before focus lands is appended, never replaced', () => {
  let value = ''
  let open = false
  for (const ch of 'Delete the file notes.txt') {
    const c = keyToChunk(key(ch), body, open)
    if (c) {
      value = applyChunk(value, c.text)
      open = true
    }
  }
  assert.equal(value, 'Delete the file notes.txt')
  assert.equal(applyChunk('abc', 'd'), 'abcd')
  assert.equal(applyChunk('', ''), '')
})
