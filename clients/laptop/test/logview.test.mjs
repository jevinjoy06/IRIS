import test from 'node:test'
import assert from 'node:assert/strict'
import {
  flagOf, filterItems, groupItems, visibleBlocks, toolHeadline, fmtSeconds, outcomeDots, sessionTitle,
  dayLabel, groupSessionsByDay, applyTail, followTarget, toMarkdown, argsLine, prettyJson, clip,
} from '../src/lib/logview.js'

const T = (s) => new Date(Date.UTC(2026, 10, 19, 9, 0, s)).toISOString()
const items = [
  { seq: 1, type: 'user', ts: T(0), text: 'clean up old.txt' },
  { seq: 2, type: 'event', tag: 'task_started', level: 'info', ts: T(1), task_id: 'a', title: 'clean up old.txt' },
  { seq: 3, type: 'event', tag: 'plan', level: 'info', ts: T(2), task_id: 'a', title: 'Plan' },
  { seq: 4, type: 'tool', ts: T(3), tool: 'execute_command', ok: false, duration_s: 30, summary: 'tool timed out after 30s', result: '{"ok": false}', task_id: 'a' },
  { seq: 5, type: 'event', tag: 'retry', level: 'warn', ts: T(34), task_id: 'a', title: 'Retrying after a model error' },
  { seq: 6, type: 'event', tag: 'fallback', level: 'warn', ts: T(36), task_id: 'a', title: 'Continuing on qwen2.5:7b' },
  { seq: 7, type: 'tool', ts: T(37), tool: 'file_list', ok: true, duration_s: 0.4, task_id: 'a' },
  { seq: 8, type: 'event', tag: 'thought', level: 'info', ts: T(38), task_id: 'a', title: 'Thinking' },
  { seq: 9, type: 'event', tag: 'confirmation', level: 'info', ts: T(40), task_id: null, title: 'Asked you to confirm' },
  { seq: 10, type: 'event', tag: 'confirmation', level: 'warn', ts: T(48), task_id: null, title: 'Confirmation declined' },
  { seq: 11, type: 'tool', ts: T(41), tool: 'file_delete', ok: false, declined: true, duration_s: 8, task_id: 'a' },
  { seq: 12, type: 'event', tag: 'task_finished', level: 'warn', outcome: 'declined', ts: T(50), task_id: 'a', title: 'You declined' },
  { seq: 13, type: 'assistant', ts: T(51), text: 'Left it alone.' },
]

test('flagOf marks failures red and declines/retries amber, ordinary rows none', () => {
  assert.equal(flagOf(items[3]), 'error')
  assert.equal(flagOf(items[10]), 'warn') // declined tool is not a malfunction
  assert.equal(flagOf(items[4]), 'warn')
  assert.equal(flagOf(items[6]), null)
  assert.equal(flagOf(items[0]), null)
  assert.equal(flagOf({ type: 'event', level: 'error' }), 'error')
  assert.equal(flagOf({ type: 'assistant', interrupted: true }), 'warn')
  assert.equal(flagOf(null), null)
})

test('filters: messages / tools / thoughts / errors', () => {
  assert.deepEqual(filterItems(items, 'messages').map((i) => i.seq), [1, 13])
  const tools = filterItems(items, 'tools').map((i) => i.seq)
  assert.ok(tools.includes(4) && tools.includes(5) && tools.includes(9) && tools.includes(12))
  assert.ok(!tools.includes(3) && !tools.includes(8)) // plan + thought hidden
  assert.equal(filterItems(items, 'all').length, items.length)
  assert.deepEqual(filterItems(items, 'errors').map((i) => i.seq), [4, 5, 6, 10, 11, 12])
  assert.deepEqual(filterItems(null, 'all'), [])
})

test('groupItems folds a task (including task-less confirmations) into one block', () => {
  const blocks = groupItems(items)
  assert.deepEqual(blocks.map((b) => b.kind), ['message', 'task', 'message'])
  const task = blocks[1]
  assert.equal(task.outcome, 'declined')
  assert.equal(task.level, 'warn')
  assert.equal(task.items.length, 11)
  assert.equal(task.items[0].tag, 'task_started')
  assert.equal(task.items.at(-1).tag, 'task_finished')
  assert.equal(task.goal, 'clean up old.txt')
})

test('an unfinished task still renders as a block; stray items become loose', () => {
  const partial = items.slice(0, 4)
  const b = groupItems(partial)
  assert.deepEqual(b.map((x) => x.kind), ['message', 'task'])
  assert.equal(b[1].outcome, null)
  const loose = groupItems([{ seq: 1, type: 'tool', tool: 'x', ts: T(0) }, items[0]])
  assert.deepEqual(loose.map((x) => x.kind), ['loose', 'message'])
})

test('visibleBlocks applies the filter before grouping', () => {
  const msgs = visibleBlocks(items, 'messages')
  assert.deepEqual(msgs.map((b) => b.kind), ['message', 'message'])
  const errs = visibleBlocks(items, 'errors')
  assert.ok(errs.length >= 1 && errs.every((b) => b.kind !== 'message'))
})

test('tool headline reads like the spec', () => {
  assert.equal(toolHeadline(items[3]), 'execute_command · failed · 30.0 s timeout')
  assert.equal(toolHeadline(items[6]), 'file_list · ok · 0.4 s')
  assert.equal(toolHeadline(items[10]), 'file_delete · declined · 8.0 s')
  assert.equal(toolHeadline({ tool: 'web_fetch', ok: false, duration_s: 2, summary: 'HTTP 500 from server' }), 'web_fetch · failed · 2.0 s · HTTP 500 from server')
  assert.equal(toolHeadline({ tool: 'x', ok: null }), 'x · no result')
  assert.equal(fmtSeconds(725), '12m 5s')
  assert.equal(fmtSeconds(null), '')
})

test('small helpers', () => {
  assert.equal(argsLine({ command: 'dir C:\\Users', n: 3 }), 'command=dir C:\\Users  n=3')
  assert.equal(argsLine({}), '')
  assert.equal(prettyJson('{"a":1}'), '{\n  "a": 1\n}')
  assert.equal(prettyJson('not json'), 'not json')
  assert.equal(clip('a  b\nc', 10), 'a b c')
  assert.equal(clip('x'.repeat(20), 5).length, 5)
})

test('session list: dots, titles, day grouping', () => {
  assert.deepEqual(outcomeDots({ done: 2, failed: 1, declined: 1 }).map((d) => d.outcome), ['failed', 'declined', 'done'])
  assert.deepEqual(outcomeDots({}), [])
  assert.equal(sessionTitle({ label: 'Cleanup' }), 'Cleanup')
  assert.equal(sessionTitle({ preview: 'hello there' }), 'hello there')
  assert.equal(sessionTitle({}), 'Untitled conversation')
  const now = Date.UTC(2026, 10, 19, 12, 0, 0)
  assert.equal(dayLabel(now - 3600e3, now), 'Today')
  assert.equal(dayLabel(now - 26 * 3600e3, now), 'Yesterday')
  assert.equal(dayLabel(null, now), 'Earlier')
  const groups = groupSessionsByDay([
    { last_active: new Date(now - 1e6).toISOString() },
    { last_active: new Date(now - 2e6).toISOString() },
    { last_active: new Date(now - 30 * 86400e3).toISOString() },
  ], now)
  assert.deepEqual(groups.map((g) => [g.label === 'Today', g.sessions.length]), [[true, 2], [false, 1]])
})

test('live tail: first poll seeds, later polls follow the newest session', () => {
  let st = applyTail(null, { cursor: '10.20', latest_session_id: 'S1', items: [{ session_id: 'S1' }] })
  assert.equal(st.changed, false) // seeding must not trigger a reload
  assert.deepEqual(followTarget(st, 'S1'), { id: 'S1', reload: false, switched: false })
  st = applyTail(st, { cursor: '11.20', latest_session_id: 'S1', items: [{ session_id: 'S1' }] })
  assert.deepEqual(followTarget(st, 'S1'), { id: 'S1', reload: true, switched: false })
  st = applyTail(st, { cursor: '12.21', latest_session_id: 'S2', items: [{ session_id: 'S2' }] })
  assert.deepEqual(followTarget(st, 'S1'), { id: 'S2', reload: true, switched: true })
  st = applyTail(st, { cursor: '12.21', latest_session_id: 'S2', items: [] }) // idle poll
  assert.equal(st.changed, false)
  assert.equal(st.cursor, '12.21')
  st = applyTail(st, { cursor: '13.21', latest_session_id: 'S2', items: [{ session_id: 'OTHER' }] })
  assert.equal(followTarget(st, 'S1').reload, false === false && followTarget(st, 'S1').switched)
})

test('markdown fallback has both sides and flagged events', () => {
  const md = toMarkdown({ session_id: 'abcdef123456', label: 'Cleanup', items })
  assert.match(md, /^# IRIS conversation: Cleanup/)
  assert.match(md, /\*\*You\*\*/)
  assert.match(md, /\*\*IRIS\*\*/)
  assert.match(md, /execute_command · failed · 30.0 s timeout/)
  assert.match(md, /\[!\] retry/)
  assert.equal(toMarkdown(null), '')
})
