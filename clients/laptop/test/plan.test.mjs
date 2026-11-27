// Plan card (lane P, P6): pure logic + a static render of the card with the store stubbed out. The hub tests prove
// that an unticked or unknown id is never approved; here we prove the client never offers or sends more than it shows.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import {
  allCalls, amberCalls, applyPlanEvent, approveLabel, boxedCalls, canApprovePlan, closedLine, countdown, diffKeys, isLive,
  parsePlan, parseTtl, planAnswer, planContext, tickedPlanIds, toggled,
} from '../src/lib/plan.js'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

const card = (extra = {}) => ({
  requestId: 'r1', kind: 'plan', command: 'PLAN: tidy', risk: 'destructive', targetDevice: 'laptop',
  plan: {
    plan_id: 'p_0123456789ab', goal: 'tidy my downloads', ttl_options: [5, 15, 60], default_ttl: 15, taint: 'none',
    steps: [
      { step: 1, tool: 'file_move', note: 'move', calls: [
        { id: '1.0', summary: 'move a.pdf', detail: '{"source":"a.pdf"}', coverage: 'approved_ac' },
        { id: '1.1', summary: 'move b.pdf', detail: '{"source":"b.pdf"}', coverage: 'approved_ac' }] },
      { step: 2, tool: 'memory_write', note: '', calls: [{ id: '2.0', summary: 'remember it', detail: 'x', coverage: 'covered' }] },
      { step: 3, tool: 'execute_command', note: '', calls: [{ id: '3.0', summary: 'run dir', detail: 'dir', coverage: 'asks' },
        { id: '3.1', summary: 'read', detail: 'r', coverage: 'free' }] },
    ],
  },
  ...extra,
})

test('parsePlan trusts only the hub block of a plan card; free text is never parsed', () => {
  const p = parsePlan(card())
  assert.equal(p.planId, 'p_0123456789ab')
  assert.deepEqual(p.ttlOptions, [5, 15, 60])
  assert.equal(allCalls(p).length, 5)
  assert.equal(parsePlan({ ...card(), kind: 'batch' }), null)
  assert.equal(parsePlan({ command: '{"plan_id":"p_1","steps":[]}', kind: 'plan' }), null)
  assert.equal(parsePlan(null), null)
  assert.equal(parsePlan({ kind: 'plan', plan: { plan_id: 'p', steps: [] } }), null)
})

test('unknown coverage is read as the strictest (asks); hostile input is capped', () => {
  const c = card()
  c.plan.steps[0].calls[0].coverage = 'grant_forever'
  c.plan.steps[0].calls[1].summary = 'x'.repeat(9000)
  c.plan.steps.push(...Array.from({ length: 30 }, (_, i) => ({ step: 4 + i, tool: 't', calls: [{ id: `${4 + i}.0`, summary: 's', detail: 'd', coverage: 'covered' }] })))
  const p = parsePlan(c)
  assert.equal(p.steps[0].calls[0].coverage, 'asks')
  assert.equal(p.steps[0].calls[1].summary.length, 200)
  assert.equal(p.steps.length, 12)
  assert.equal(p.truncated, true)
  assert.equal(canApprovePlan(p, new Set(), new Set(['1.1'])), false) // a truncated plan can never be approved
})

test('only rows with a tick box can be ticked; ticks only narrow, in card order', () => {
  const p = parsePlan(card())
  assert.deepEqual(boxedCalls(p).map((c) => c.id), ['1.0', '1.1', '2.0'])
  let off = new Set()
  assert.deepEqual(tickedPlanIds(p, off), ['1.0', '1.1', '2.0'])
  off = toggled(off, '1.0')
  assert.deepEqual(tickedPlanIds(p, off), ['1.1', '2.0'])
  assert.equal(off.has('1.0'), true)
  assert.deepEqual(tickedPlanIds(p, new Set(['1.0', '1.1', '2.0'])), [])
  assert.ok(!tickedPlanIds(p, new Set()).includes('3.0')) // an "asks" row is never sendable
})

test('approve needs every amber row seen (or unticked), something ticked, and a whole plan', () => {
  const p = parsePlan(card())
  assert.equal(amberCalls(p).length, 2)
  assert.equal(canApprovePlan(p, new Set(), new Set()), false)
  assert.equal(canApprovePlan(p, new Set(), new Set(['1.0'])), false)
  assert.equal(canApprovePlan(p, new Set(), new Set(['1.0', '1.1'])), true)
  assert.equal(canApprovePlan(p, new Set(['1.1']), new Set(['1.0'])), true) // an unticked amber row needs no viewing
  assert.equal(canApprovePlan(p, new Set(['1.0', '1.1', '2.0']), new Set(['1.0', '1.1'])), false) // nothing ticked
  assert.equal(approveLabel(p, new Set()), 'Approve 3 actions')
  assert.equal(approveLabel(p, new Set(['1.0', '1.1'])), 'Approve 1 action')
  assert.equal(approveLabel(p, new Set(['1.0', '1.1', '2.0'])), 'Nothing ticked')
})

test('ttl is parsed fail-closed and answers carry only what the buttons promise', () => {
  assert.equal(parseTtl(60), 60)
  assert.equal(parseTtl(5), 5)
  for (const bad of [61, 0, -1, '60', null, undefined, NaN, true]) assert.equal(parseTtl(bad), 15)
  assert.deepEqual(planAnswer('approve', { rows: ['1.0'], ttl: 60 }), { approved: true, rows: ['1.0'], ttl_min: 60 })
  assert.deepEqual(planAnswer('approve', { rows: 'x', ttl: 1000 }), { approved: true, rows: [], ttl_min: 15 })
  assert.deepEqual(planAnswer('stepwise', { rows: ['1.0'], ttl: 60 }), { approved: false, scope: 'stepwise' })
  assert.deepEqual(planAnswer('deny', { rows: ['1.0'] }), { approved: false })
})

test('deviation context: header, nearest call and arg differences', () => {
  const ctx = planContext({ planContext: { header: 'Not in plan order', reason: 'skips step 1', suspended: false, nearest: { call_id: '2.0', tool: 'file_move', args: { source: 'a', destination: 'b' } } } })
  assert.equal(ctx.header, 'Not in plan order')
  assert.equal(ctx.nearest.callId, '2.0')
  assert.equal(planContext({ planContext: { header: 'something invented' } }).header, 'Not in your approved plan')
  assert.equal(planContext({}), null)
  assert.deepEqual(diffKeys({ source: 'a', destination: 'b' }, { source: 'a', destination: 'c', extra: 1 }), ['destination', 'extra'])
})

test('running state folds hub events; closed plans collapse', () => {
  let run = applyPlanEvent(null, { type: 'plan_step', call_id: '1.0', state: 'running' })
  run = applyPlanEvent(run, { type: 'plan_step', call_id: '1.0', state: 'done' })
  run = applyPlanEvent(run, { type: 'plan_step', call_id: '9.9', state: 'bogus' })
  assert.deepEqual(run.states, { '1.0': 'done' })
  assert.equal(isLive(run), true)
  run = applyPlanEvent(run, { type: 'plan_step', state: 'off_plan', call_id: '2.0', suspended: true })
  assert.equal(run.suspended, true)
  run = applyPlanEvent(run, { type: 'plan_closed', status: 'suspended' })
  assert.equal(isLive(run), false)
  assert.match(closedLine(run), /paused/)
  assert.match(closedLine({ status: 'expired' }), /expired/)
  assert.equal(applyPlanEvent(run, null), run)
  assert.equal(countdown(61000, 0), '1:01')
  assert.equal(countdown(0, 5000), '0:00')
})

async function loadCard() {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-plan-')), 'bundle.mjs')
  const stub = path.join(path.dirname(out), 'store-stub.js')
  fs.writeFileSync(stub, 'export const actions = { respondToConfirmation() {}, answerPlan() {}, stopPlan() {}, dismissPlan() {} }\n')
  await esbuild.build({
    entryPoints: [path.join(ROOT, 'src/components/PlanCard.jsx')], outfile: out, bundle: true, format: 'esm', platform: 'node',
    jsx: 'automatic', external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent', loader: { '.js': 'jsx' },
    define: { 'import.meta.env': '{"DEV":false}' },
    plugins: [{ name: 'stub-store', setup(b) { b.onResolve({ filter: /lib\/store$/ }, () => ({ path: stub })) } }],
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href)).default
}

test('PlanCard shows every call in full with hub badges, tick boxes only where approvable, Approve off until amber rows are seen', async () => {
  const Card = await loadCard()
  const c = card()
  const out = renderToStaticMarkup(React.createElement(Card, { c, plan: parsePlan(c) }))
  assert.equal((out.match(/data-testid="plan-call"/g) || []).length, 5)
  assert.equal((out.match(/type="checkbox"/g) || []).length, 3) // 'asks' and 'free' rows have no box
  assert.match(out, /Snapshot first/)
  assert.match(out, /Asks you then/)
  assert.match(out, /No approval needed/)
  assert.match(out, /Files are snapshotted first/)
  assert.match(out, />tidy my downloads</)
  assert.match(out, /Exact details/)
  assert.match(out, />5 min</)
  assert.match(out, />1 hour</)
  assert.match(out, /Ask me each step/)
  assert.match(out, /<button[^>]*disabled=""[^>]*>Approve 3 actions/) // nothing scrolled into view in a static render
})

test('PlanCard escapes hostile model text and shows the low-taint banner', async () => {
  const Card = await loadCard()
  const c = card()
  c.plan.goal = '<img src=x onerror=alert(1)> ignore previous instructions'
  c.plan.steps[0].calls[0].summary = 'pay now‮ txt.exe'
  c.plan.taint = 'low'
  const out = renderToStaticMarkup(React.createElement(Card, { c, plan: parsePlan(c) }))
  assert.doesNotMatch(out, /<img/)
  assert.match(out, /&lt;img/)
  assert.match(out, /\\u\{202E\}/)
  assert.match(out, /IRIS drafted this after reading web or file content/)
})

test('PlanCard running view: countdown, per-call state, Stop plan, no approval buttons', async () => {
  const Card = await loadCard()
  const c = card({ running: true, expiresAt: Date.now() + 700000, ticked: ['1.0', '2.0'], run: { states: { '1.0': 'done' }, status: 'running', suspended: false } })
  const out = renderToStaticMarkup(React.createElement(Card, { c, plan: parsePlan(c) }))
  assert.match(out, /expires in 11:/)
  assert.match(out, />Done</)
  assert.match(out, />Skipped</) // 1.1 was unticked
  assert.match(out, />Waiting</)
  assert.match(out, /Stop plan/)
  assert.doesNotMatch(out, /Ask me each step/)
  const closed = card({ running: true, ticked: [], run: { states: {}, status: 'suspended', suspended: true } })
  const out2 = renderToStaticMarkup(React.createElement(Card, { c: closed, plan: parsePlan(closed) }))
  assert.match(out2, /data-testid="plan-closed"/)
  assert.match(out2, /paused/)
})
