import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { pillLabel, isReadOnlyWeb, reversibility, sentenceFor, whyLine, humanWhy, factsFor } from '../src/lib/approval.js'
import { stackLayout, STACK_AFTER } from '../src/lib/approvalStack.js'
import { buildChecklist } from '../src/lib/onboarding.js'
import { googleIssue } from '../src/lib/health.js'

const src = (p) => fs.readFileSync(new URL(`../src/${p}`, import.meta.url), 'utf8')
const REASON = 'web/file content is in context and this action could be steered by it'
const get = { tool: 'http_request', risk: 'destructive', reason: REASON, command: 'GET https://api.weatherapi.com/v1/current.json?key=demo&q=x' }

test('a read-only web GET is not labelled Destructive or "Can\u2019t undo"; the risk field is untouched', () => {
  assert.equal(pillLabel(get), 'Outbound request')
  assert.equal(isReadOnlyWeb(get), true)
  assert.equal(reversibility(get).level, 'readonly')
  assert.doesNotMatch(reversibility(get).label, /undo/i)
  assert.equal(get.risk, 'destructive') // gate class stays; display only
  assert.deepEqual(factsFor(get), [['Site', 'api.weatherapi.com']])
  assert.equal(whyLine(get), '') // no "deletes or changes things" line on a fetch
})

test('anything that is not clearly a read-only GET keeps its fail-closed label', () => {
  for (const c of [
    { ...get, command: 'POST https://x.example/api' },
    { ...get, command: 'GET file:///C:/secret' },
    { ...get, tool: 'file_delete', command: 'GET https://x.example' },
    { ...get, risk: 'spend' },
  ]) {
    assert.equal(isReadOnlyWeb(c), false, c.command)
    assert.equal(pillLabel(c), null)
    assert.equal(reversibility(c).level, 'no')
  }
  assert.equal(pillLabel({ ...get, command: 'POST https://x', kindLabel: 'Sends a form' }), 'Sends a form') // hub label wins
})

test('the visible headline is the plain-words line; the technical reason is kept for the exact details', () => {
  assert.match(sentenceFor(get), /checking it.s really what you want/)
  assert.doesNotMatch(sentenceFor(get), /steered by it/)
  assert.equal(sentenceFor({ ...get, whyHuman: 'Plain.' }), 'Plain.')
  assert.equal(humanWhy({ reason: 'something else' }), '')
  // the same reason also covers names and other text that did not come from the owner
  assert.equal(humanWhy({ reason: REASON }), "This came after I read text or names that didn't come from you, so I'm checking it's really what you want.")
  assert.equal(sentenceFor({ tool: 'x', reason: 'something else' }), 'something else')
  const parts = src('components/ApprovalParts.jsx')
  assert.match(parts, /Why the gate asked/)
  assert.match(src('components/ConfirmCard.jsx'), /reason=\{humanWhy\(c\) \? c\.reason : ''\}/)
})

test('more than two approvals stack: first expanded, the rest one-liners; Review promotes a row', () => {
  const mk = (n) => Array.from({ length: n }, (_, i) => ({ requestId: `r${i}`, tool: 'file_delete', command: `delete f${i}` }))
  assert.equal(STACK_AFTER, 2)
  assert.deepEqual(stackLayout(mk(2)).rest, [])
  const s = stackLayout(mk(5))
  assert.equal(s.stacked, true)
  assert.deepEqual(s.open.map((c) => c.requestId), ['r0'])
  assert.equal(s.rest.length, 4)
  assert.deepEqual(stackLayout(mk(5), 'r3').open.map((c) => c.requestId), ['r3'])
  const comp = src('components/ApprovalStack.jsx')
  assert.doesNotMatch(comp, /respondToConfirmation\([^)]*true/, 'a collapsed row can never approve')
  assert.match(comp, /more below/)
  assert.match(src('components/CommandCenter.jsx'), /<ApprovalStack /)
})

test('onboarding and notices speak plainly and keep the command behind "Show the command"', () => {
  const g = buildChecklist({ doctor: null, google: { authorized: false }, devices: [], connected: true }).find((i) => i.id === 'google')
  assert.doesNotMatch(g.body, /python|scripts\//)
  assert.equal(g.action.view, 'connections')
  assert.match(g.action.label, /Connections/)
  assert.equal(g.hint, 'python scripts/google_auth.py')
  assert.match(src('components/OnboardingCard.jsx'), /<details[^]*Show the command/)
  assert.match(src('components/HealthBanner.jsx'), /Show the command/)
  for (const cfg of [{ configured: false }, { configured: true, authorized: false }]) {
    const i = googleIssue(cfg)
    assert.doesNotMatch(i.body, /python|scripts\/|README/)
    assert.equal(i.actions[0].view, 'connections')
  }
})

test('no jargon (script names, env vars, paths) in owner-facing client strings outside command disclosures', () => {
  for (const f of ['lib/onboarding.js', 'lib/health.js']) {
    const lines = src(f).split('\n').filter((l) => /(TAVILY|hub\/\.env|google_auth|integrations\/README)/.test(l))
    for (const l of lines) assert.match(l, /hint|\/\/|NEVER/, `${f}: ${l.trim()}`)
  }
})

test('LatestExchange: the question is its own row (not sticky), steps and reply scroll below it', () => {
  const s = src('components/LatestExchange.jsx')
  assert.doesNotMatch(s, /sticky top-0/)
  assert.ok(s.indexOf('exchange-user') < s.indexOf('exchange-scroll'))
  assert.match(s, /min-h-\[4\.5rem\]/)
})
