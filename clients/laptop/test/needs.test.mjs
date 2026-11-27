// r7 U8: the Needs you queue. Ordering, item kinds, the badge (decisions only), worst-case counts, and the rule that the
// view reuses the real cards so no approval gate can be bypassed from here.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { MAX_SHOWN, buildNeeds, isActionable, isDecision, needsBadge, needsCount, needsNote } from '../src/lib/needs.js'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const conf = (id, extra = {}) => ({ requestId: id, tool: 'send_email', risk: 'outbound', command: 'send_email --to a@b.co', at: 1000, ...extra })
const undoable = (id, at) => conf(id, { tool: 'file_move', risk: 'none', undoable: true, command: 'move a to b', at })
const plan = (id, extra = {}) => ({ requestId: id, kind: 'plan', plan: { plan_id: `p_${id}` }, at: 500, ...extra })
const card = (id, extra = {}) => ({ id, level: 'suggest', title: 't', actions: [{ id: 'ok', label: 'Do it' }], receivedAt: 2000, ...extra })
const ids = (r) => r.items.map((i) => i.id)

test('empty state: nothing waiting, no badge, no note', () => {
  const r = buildNeeds({})
  assert.deepEqual(r.items, [])
  assert.equal(r.count, 0)
  assert.equal(needsBadge(0), '')
  assert.equal(needsNote(0), undefined)
  assert.equal(buildNeeds({ confirmations: null, cards: undefined }).total, 0, 'malformed slices never throw')
})

test('order: blocking first, can\'t undo before can undo, then oldest first; then held, proactive, memory, deck', () => {
  const r = buildNeeds({
    confirmations: [undoable('u-new', 3000), undoable('u-old', 1000), conf('send-new', { at: 4000 }), conf('send-old', { at: 2000 }), plan('plan')],
    deviceRequests: [{ user_code: 'ABCD-1234' }],
    approvals: [{ id: 1 }], quarantine: [{ id: 2 }, { id: 3 }], cards: [card('c1'), card('info', { level: 'info' })],
  }, { decks: 2 })
  assert.deepEqual(ids(r), ['c:send-old', 'c:send-new', 'c:plan', 'd:ABCD-1234', 'c:u-old', 'c:u-new', 'held', 'p:c1', 'memory', 'deck'])
})

test('kinds: plan cards are plans, running plans are listed apart and never counted', () => {
  const r = buildNeeds({ confirmations: [plan('a'), plan('b', { running: true }), conf('x')] })
  assert.deepEqual(r.items.map((i) => i.kind).sort(), ['approval', 'plan'])
  assert.equal(r.running.length, 1)
  assert.equal(r.count, 2)
  assert.equal(isDecision(plan('b', { running: true })), false)
  assert.match(needsNote(0, 1), /still running/)
})

test('badge counts decisions only: info cards, snoozed cards and draft decks never count', () => {
  const now = 10_000
  const state = {
    confirmations: [conf('a'), plan('p', { running: true })], deviceRequests: [{ user_code: 'X' }], approvals: [{ id: 1 }], quarantine: [{ id: 1 }],
    cards: [card('ok'), card('info', { level: 'info' }), card('snoozed', { snoozedUntil: now + 1 }), card('noact', { actions: [] }), card('confirm', { kind: 'confirmation', level: 'info', actions: [] })],
  }
  assert.equal(needsCount(state, now), 1 + 1 + 1 + 1 + 2)
  assert.equal(buildNeeds(state, { decks: 5 }, now).count, 6, 'decks are a link, not a decision')
  assert.equal(isActionable(card('x', { level: 'warn' })), true)
  assert.equal(isActionable(null), false)
})

test('badge text and note wording', () => {
  assert.equal(needsBadge(7), '7')
  assert.equal(needsBadge(99), '99')
  assert.equal(needsBadge(100), '99+')
  assert.equal(needsNote(1), '1 decision is waiting. Nothing here runs until you decide.')
  assert.equal(needsNote(3), '3 decisions are waiting. Nothing here runs until you decide.')
})

test('worst case: 30 and 300 pending approvals keep a stable order and an honest count', () => {
  const many = (n) => Array.from({ length: n }, (_, i) => (i % 2 ? conf(`s${i}`, { at: 5000 - i }) : undoable(`m${i}`, 5000 - i)))
  const r30 = buildNeeds({ confirmations: many(30) })
  assert.equal(r30.count, 30)
  const levels = r30.items.map((i) => i.level)
  assert.deepEqual(levels, [...levels].sort((a, b) => ({ no: 0, unknown: 1, undo: 2 }[a] - { no: 0, unknown: 1, undo: 2 }[b])), 'can\'t undo ahead of can undo')
  const sends = r30.items.filter((i) => i.level === 'no').map((i) => i.ref.at)
  assert.deepEqual(sends, [...sends].sort((a, b) => a - b), 'oldest first inside a level')
  assert.equal(buildNeeds({ confirmations: many(300) }).count, 300)
  assert.ok(MAX_SHOWN <= 50)
  // a card without a request id (malformed) is dropped, never rendered or counted as a card
  assert.equal(buildNeeds({ confirmations: [{ tool: 'x' }] }).items.length, 0)
})

test('the view reuses the real cards and sections: no approval gate is re-implemented', () => {
  const src = fs.readFileSync(path.join(ROOT, 'src/views/NeedsYouView.jsx'), 'utf8')
  for (const part of ['ConfirmCard', 'DeviceRequestCard', 'ProactiveCard', 'ApprovalsSection', 'QuarantineSection']) assert.match(src, new RegExp(`<${part}\\b`), part)
  assert.doesNotMatch(src, /respondToConfirmation|decideDevice|proactiveAction|\/decide|\/promote/, 'the view never answers a card itself')
  assert.doesNotMatch(src, /approveAll|Approve all|batch/i, 'foreverGated and tainted approvals are never batched here')
  assert.match(src, /role="status"/, 'count changes are announced')
  assert.match(src, /Nothing needs you/)
  assert.equal((src.match(/Nothing needs you/g) || []).length, 1, 'the empty state says it once; the live region uses different words')
})

test('CommandCenter wires the view and the decision-only badge; the old interim page is gone', () => {
  const cc = fs.readFileSync(path.join(ROOT, 'src/components/CommandCenter.jsx'), 'utf8')
  assert.match(cc, /needs: NeedsYouView/)
  assert.match(cc, /useStore\(selectNeedsCount\)/)
  assert.ok(!fs.existsSync(path.join(ROOT, 'src/components/NeedsQueue.jsx')))
})
