import test from 'node:test'
import assert from 'node:assert/strict'
import { addVisibleTime, autoDismisses, expired, feedbackMessage, openAllowed, shouldToast, VISIBLE_TTL_MS } from '../src/lib/cards.js'

test('info cards expire only after 8 s of focused visible time', () => {
  const card = { id: 'a', level: 'info' }
  let v = 0
  for (let i = 0; i < 20; i++) v = addVisibleTime(v, { focused: false }, 1000) // unfocused: clock stands still
  assert.equal(v, 0)
  assert.equal(expired(card, v), false)
  for (let i = 0; i < 7; i++) v = addVisibleTime(v, { focused: true }, 1000)
  assert.equal(expired(card, v), false)
  v = addVisibleTime(v, { focused: true }, 1000)
  assert.equal(v, VISIBLE_TTL_MS)
  assert.equal(expired(card, v), true)
  assert.equal(addVisibleTime(5000, { focused: true, visible: false }, 1000), 5000)
})

test('warn, suggest, sticky, toast and confirmation cards never auto-dismiss', () => {
  for (const c of [
    { level: 'warn' },
    { level: 'suggest' },
    { level: 'info', sticky: true },
    { level: 'info', toast: true },
    { level: 'info', kind: 'confirmation' },
  ]) {
    assert.equal(autoDismisses(c), false)
    assert.equal(expired(c, 10 ** 9), false)
  }
  assert.equal(autoDismisses({}), true)
})

test('OS toast only when unfocused and the card matters', () => {
  assert.equal(shouldToast({ level: 'warn' }, false), true)
  assert.equal(shouldToast({ level: 'suggest' }, false), true)
  assert.equal(shouldToast({ level: 'info', toast: true }, false), true)
  assert.equal(shouldToast({ level: 'info' }, false), false)
  assert.equal(shouldToast({ level: 'warn' }, true), false)
  assert.equal(shouldToast({ level: 'warn', handled: 'dismiss' }, false), false)
  assert.equal(shouldToast(null, false), false)
})

test('open links respect the host allowlist', () => {
  assert.equal(openAllowed('https://meet.google.com/abc-defg-hij'), true)
  assert.equal(openAllowed('https://us02web.zoom.us/j/123'), true)
  assert.equal(openAllowed('https://teams.microsoft.com/l/meetup-join/x'), true)
  assert.equal(openAllowed('https://github.com/org/repo'), true)
  assert.equal(openAllowed('https://canvas.school.edu/courses/1', ['canvas.school.edu']), true)
  assert.equal(openAllowed('https://canvas.school.edu/courses/1'), false)
  assert.equal(openAllowed('http://meet.google.com/x'), false)
  assert.equal(openAllowed('https://evil.example/meet.google.com'), false)
  assert.equal(openAllowed('https://meet.google.com.evil.example/x'), false)
  assert.equal(openAllowed('https://user:pw@github.com/x'), false)
  assert.equal(openAllowed('javascript:alert(1)'), false)
  assert.equal(openAllowed('not a url'), false)
})

test('nudge_feedback wire message', () => {
  assert.deepEqual(feedbackMessage({ id: 'n1' }, 'dismiss'), { type: 'nudge_feedback', nudge_id: 'n1', verdict: 'dismiss' })
  const snooze = feedbackMessage({ id: 'n1' }, 'snooze', 1234567890123)
  assert.equal(snooze.until, 1234567890123)
  assert.ok(feedbackMessage({ id: 'n1' }, 'snooze').until > Date.now())
  assert.equal(feedbackMessage({ id: 'n1' }, 'explode'), null)
  assert.equal(feedbackMessage({}, 'dismiss'), null)
})
