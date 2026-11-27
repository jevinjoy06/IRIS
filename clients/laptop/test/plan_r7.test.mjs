// r7 U9: plan card presentation. Shapes + words for coverage, sentence = the hub's goal, approve label counts ticks,
// deviation side by side, worst-case lengths, and the safety rules the redesign must not lose.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { SHAPE, TTL_LABEL, approveLabel, parsePlan, rowNotes, summaryChips } from '../src/lib/plan.js'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

const call = (id, coverage, summary = `do ${id}`) => ({ id, summary, detail: `{"id":"${id}"}`, coverage })
const plan = (steps, extra = {}) => parsePlan({ kind: 'plan', plan: { plan_id: 'p_1', goal: 'Tidy the Downloads folder', ttl_options: [5, 15, 60], default_ttl: 15, taint: 'none', steps, ...extra } })
const mockPlan = () => plan([
  { step: 1, tool: 'file_list', calls: [call('1', 'free', 'List what is in Downloads')] },
  { step: 2, tool: 'file_move', calls: [call('2', 'approved_ac', 'Make 4 folders')] },
  { step: 3, tool: 'file_move', calls: [call('3', 'approved_ac', 'Move 37 files')] },
  { step: 4, tool: 'file_delete', calls: [call('4', 'asks', 'Delete setup_old.exe')] },
])

test('summary chips: ring, dot and square with the doc wording; run count follows the ticks', () => {
  const p = mockPlan()
  assert.deepEqual(summaryChips(p).map((c) => [c.shape, c.text]), [
    ['ring', '1 just looks'], ['dot', '2 run when you approve'], ['square', '1 asks again when it gets there'],
  ])
  assert.deepEqual(summaryChips(p, new Set(['2', '3'])).map((c) => c.shape), ['ring', 'square'], 'nothing left ticked: no "run" chip')
  assert.equal(summaryChips(p, new Set(['3'])).find((c) => c.shape === 'dot').text, '1 run when you approve')
  assert.equal(SHAPE.free, 'ring')
  assert.equal(SHAPE.asks, 'square')
  assert.equal(SHAPE.covered, SHAPE.approved_ac)
})

test('approve label counts ticks, steps when one call per step, otherwise actions', () => {
  const p = mockPlan()
  assert.equal(approveLabel(p, new Set()), 'Approve 2 steps')
  assert.equal(approveLabel(p, new Set(['2'])), 'Approve 1 step')
  assert.equal(approveLabel(p, new Set(['2', '3'])), 'Nothing ticked')
  const multi = plan([{ step: 1, tool: 't', calls: [call('a', 'covered'), call('b', 'covered')] }])
  assert.equal(approveLabel(multi, new Set()), 'Approve 2 actions')
})

test('row notes never promise more than the hub said; unknown coverage reads as asks', () => {
  assert.equal(rowNotes({ coverage: 'approved_ac' }).chip.label, 'Can undo')
  assert.equal(rowNotes({ coverage: 'covered' }).chip, null)
  assert.equal(rowNotes({ coverage: 'asks' }).chip.label, 'Asks you then')
  const p = plan([{ step: 1, tool: 't', calls: [{ id: '1', summary: 's', detail: 'd', coverage: 'bogus' }] }])
  assert.equal(p.steps[0].calls[0].coverage, 'asks')
  assert.deepEqual(Object.keys(TTL_LABEL), ['5', '15', '60'])
  assert.equal(TTL_LABEL[60], '1 hour')
})

async function load(entry) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-planr7-')), 'bundle.mjs')
  const stub = path.join(path.dirname(out), 'store-stub.js')
  fs.writeFileSync(stub, 'export const actions = { respondToConfirmation() {}, answerPlan() {}, stopPlan() {}, dismissPlan() {} }\n')
  await esbuild.build({
    entryPoints: [path.join(ROOT, entry)], outfile: out, bundle: true, format: 'esm', platform: 'node',
    jsx: 'automatic', external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent', loader: { '.js': 'jsx' },
    define: { 'import.meta.env': '{"DEV":false}' },
    plugins: [{ name: 'stub-store', setup(b) { b.onResolve({ filter: /lib\/store$/ }, () => ({ path: stub })) } }],
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return import(pathToFileURL(out).href)
}

test('PlanCard renders the mockup: kind line, sentence, shape chips, numbered steps, TTL, quiet cancel, counted approve', async () => {
  const { default: Card } = await load('src/components/PlanCard.jsx')
  const p = mockPlan()
  const c = { requestId: 'r1', kind: 'plan', targetDevice: 'DESK', risk: 'destructive' }
  const out = renderToStaticMarkup(React.createElement(Card, { c, plan: p }))
  assert.match(out, /A plan to approve/)
  assert.match(out, /data-testid="plan-goal"[^>]*>Tidy the Downloads folder</)
  assert.match(out, /data-shape="ring"/)
  assert.match(out, /data-shape="dot"/)
  assert.match(out, /data-shape="square"/)
  assert.match(out, /1 just looks/)
  assert.match(out, />15 min</)
  assert.match(out, />1 hour</)
  assert.match(out, /Approval lasts/)
  assert.match(out, /Ask me each step/)
  assert.match(out, /Approve 2 steps/)
  assert.match(out, /Asks you then/)
  assert.equal((out.match(/data-testid="plan-call"/g) || []).length, 4)
  assert.doesNotMatch(out, /file_move|file_delete/, 'raw tool names stay off the owner surface')
  assert.doesNotMatch(out, /«/, 'goal is a sentence, not a quoted model title')
})

test('PlanCard worst case: 40-char unbroken names, 300-char goal, 60 calls, bidi and Hebrew text stay inside the card', async () => {
  const { default: Card } = await load('src/components/PlanCard.jsx')
  const steps = Array.from({ length: 12 }, (_, i) => ({ step: i + 1, tool: 't', calls: Array.from({ length: 5 }, (_, j) => call(`${i}.${j}`, j === 0 ? 'approved_ac' : j === 1 ? 'asks' : 'covered', `Move ${'N'.repeat(40)}.xlsx \u202efdp.exe שלום 😀`)) }))
  const p = plan(steps, { goal: `Reorganise ${'Q'.repeat(300)} folder` })
  const out = renderToStaticMarkup(React.createElement(Card, { c: { requestId: 'r1', targetDevice: 'D'.repeat(40) }, plan: p }))
  assert.equal((out.match(/data-testid="plan-call"/g) || []).length, 60)
  assert.match(out, /\\u\{202E\}/, 'bidi override is shown as an escape, never applied')
  assert.doesNotMatch(out, /\u202e/)
  assert.match(out, /overflow-wrap:anywhere/)
  assert.match(out, /max-h-\[46dvh\]/, 'the step list scrolls inside the card so the buttons stay in view')
  assert.match(out, /Approve \d+ actions/)
})

test('PlanCard keeps the safety rules: Approve disabled until amber rows are seen, no Y key, re-arm on swapped content', () => {
  const src = fs.readFileSync(path.join(ROOT, 'src/components/PlanCard.jsx'), 'utf8')
  assert.match(src, /canApprovePlan\(plan, off, seen\)/)
  assert.match(src, /Date\.now\(\) >= armedAt\.current/)
  assert.match(src, /e\.repeat/, 'held key ignored')
  assert.doesNotMatch(src, /key\.toLowerCase\(\) === 'y'/, 'a plan card has no Y shortcut')
  assert.doesNotMatch(src, /key === 'Enter'/, 'Enter never approves')
  assert.match(src, /armedAt\.current = Date\.now\(\) \+ 700/)
  assert.match(src, /setOff\(new Set\(\)\)/, 'ticks reset when the card content changes')
})

test('PlanDeviation: nearest plan call and the requested call side by side, only differing fields marked in words', async () => {
  const { PlanDeviation } = await load('src/components/PlanCard.jsx')
  const off = { header: 'Not in your approved plan', reason: 'asks for a different folder', suspended: false, nearest: { callId: '3', tool: 'file_move', args: { source: 'a.pdf', destination: 'Documents' } } }
  const c = { tool: 'file_move', command: JSON.stringify({ source: 'a.pdf', destination: 'C:/Windows' }) }
  const out = renderToStaticMarkup(React.createElement(PlanDeviation, { off, c }))
  assert.match(out, /Not in the plan you approved/)
  assert.match(out, /In your plan/)
  assert.match(out, /Asking now/)
  assert.equal((out.match(/\(differs\)/g) || []).length, 2, 'one differing field on each side')
  assert.match(out, /Documents/)
  assert.match(out, /C:\/Windows/)
  const order = renderToStaticMarkup(React.createElement(PlanDeviation, { off: { ...off, header: 'Not in plan order', suspended: true }, c }))
  assert.match(order, /Not in the order you approved/)
  assert.match(order, /plan paused/)
  const text = renderToStaticMarkup(React.createElement(PlanDeviation, { off, c: { tool: 'x', command: 'free text summary' } }))
  assert.doesNotMatch(text, /Asking now/, 'a non-JSON command is not compared')
})
