import test from 'node:test'
import assert from 'node:assert/strict'
import { filterItems, cleanText, permissionSummary, toMarkdown, FILTERS, flagOf } from '../src/lib/logview.js'

const items = [
  { seq: 1, type: 'user', text: 'x', ts: '2026-01-01T00:00:00Z' },
  { seq: 2, type: 'event', tag: 'permission', level: 'info', title: 'asked to run execute_command - reason: taint:web - approved after 3.2 s', ts: '2026-01-01T00:00:01Z' },
  { seq: 3, type: 'event', tag: 'permission', level: 'warn', title: 'asked to run file_delete - denied after 8.0 s', ts: '2026-01-01T00:00:02Z' },
  { seq: 4, type: 'event', tag: 'confirmation', level: 'warn', title: 'legacy', ts: '2026-01-01T00:00:03Z' },
  { seq: 5, type: 'event', tag: 'plan', level: 'info', title: 'Plan', ts: '2026-01-01T00:00:04Z' },
]

test('permission prompts filter chip exists and selects new + legacy rows', () => {
  assert.ok(FILTERS.some((f) => f.id === 'permissions'))
  assert.deepEqual(filterItems(items, 'permissions').map((i) => i.seq), [2, 3, 4])
  assert.ok(filterItems(items, 'tools').some((i) => i.seq === 2)) // visible at the Tools level too
  assert.deepEqual(filterItems(items, 'errors').map((i) => i.seq), [3, 4]) // denied is flagged
  assert.equal(flagOf(items[1]), null)
})

test('permission summary text, empty when there were none', () => {
  assert.equal(permissionSummary({ prompts: 3, approved: 1, denied: 1, timeout: 0, auto_scope: 1, pending: 0 }),
    '3 permission prompts: 1 approved, 1 auto, 1 denied')
  assert.equal(permissionSummary({ prompts: 1, pending: 1 }), '1 permission prompt: 1 waiting')
  assert.equal(permissionSummary({ prompts: 0 }), '')
  assert.equal(permissionSummary(undefined), '')
})

test('cleanText neutralises escapes, controls and bidi; keeps newlines', () => {
  const evil = 'a\u001b[2Jb\u001b]0;pwned\u0007c\rFAKE\u009b31m d\u0008‮end\nIRIS> x'
  const out = cleanText(evil)
  assert.ok(!/[\u0000-\u0008\u000b-\u001f\u007f-\u009f‮]/.test(out.replace(/\n/g, '')))
  assert.ok(!out.includes('pwned') && !out.includes('2J'))
  assert.ok(out.includes('\n') && out.includes('\\u000d'))
})

test('markdown fallback is sanitised', () => {
  const md = toMarkdown({ session_id: 'abcdef123456', items: [{ type: 'user', ts: '2026-01-01T00:00:00Z', text: 'hi\u001b[2J\r‮' }] })
  assert.ok(!/[\u001b\r‮]/.test(md))
})
