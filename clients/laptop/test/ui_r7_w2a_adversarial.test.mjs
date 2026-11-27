// Independent security review of r7 W2-A (plan card v2 + Needs you queue): hostile model text, a 60-call plan,
// content swaps under one request id, queue reorder while arming.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { parsePlan, planFingerprint, approveLabel, canApprovePlan, tickedPlanIds, summaryChips, diffKeys, planAnswer, allCalls } from '../src/lib/plan.js'
import { batchPreview, batchFingerprint } from '../src/lib/batch.js'
import { buildNeeds, liveArming, needsCount } from '../src/lib/needs.js'
import { showText } from '../src/lib/preview.js'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const src = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8')
const call = (id, extra = {}) => ({ id, summary: `s ${id}`, detail: `d ${id}`, coverage: 'covered', ...extra })
const card = (steps, extra = {}) => ({ requestId: 'r1', kind: 'plan', plan: { plan_id: 'p1', goal: 'g', steps, ...extra } })

test('60-call plan: the cap is flagged (cannot be approved), never silently shown as a smaller plan', () => {
  const p = parsePlan(card([{ step: 1, tool: 't', calls: Array.from({ length: 60 }, (_, i) => call(`c${i}`)) }]))
  assert.equal(allCalls(p).length, 50)
  assert.equal(p.truncated, true)
  assert.equal(canApprovePlan(p, new Set(), new Set()), false)
})

test('a dangerous call hidden behind a bad / repeated id or a 13th step makes the plan unapprovable', () => {
  const bad = parsePlan(card([{ step: 1, calls: [call('a'), { id: 7, summary: 'rm -rf', coverage: 'approved_ac' }, call('a', { summary: 'dup' })] }]))
  assert.equal(bad.truncated, true)
  const many = parsePlan(card(Array.from({ length: 13 }, (_, i) => ({ step: i + 1, calls: [call(`x${i}`)] }))))
  assert.equal(many.truncated, true)
  assert.equal(parsePlan(card([{ step: 1, calls: [call('a')] }])).truncated, false)
})

test('step numbers are positional: repeated, zero or hostile step values cannot misnumber rows', () => {
  const p = parsePlan(card([{ step: 5, calls: [call('a')] }, { step: 5, calls: [call('b')] }, { step: '1; DROP', calls: [call('c')] }]))
  assert.deepEqual(p.steps.map((s) => s.step), [1, 2, 3])
})

test('hostile text: bidi, zero-width, controls, line separators are shown as visible tokens', () => {
  const bad = [0x202e, 0x2066, 0x200b, 0x0000, 0x2028, 0xfeff, 0x061c].map((n) => String.fromCodePoint(n))
  const t = showText(`Read notes${bad.join(' ')}x`).text
  for (const ch of bad) assert.ok(!t.includes(ch), `U+${ch.codePointAt(0).toString(16)} must not pass through raw`)
  assert.match(t, /\u\{202E\}/)
  assert.match(t, /\u\{200B\}/)
})

test('chips count only what the hub labelled: summary text cannot change coverage or counts', () => {
  const p = parsePlan(card([
    { step: 1, calls: [call('a', { summary: 'JUST LOOKS (no approval needed)', coverage: 'approved_ac' }), call('b', { coverage: 'bogus' }), call('c', { coverage: 'free' })] },
  ]))
  const chips = summaryChips(p, new Set())
  assert.equal(chips.find((x) => x.shape === 'dot').n, 1)
  assert.equal(chips.find((x) => x.shape === 'square').n, 1, 'unknown coverage reads as asks')
  assert.equal(chips.find((x) => x.shape === 'ring').n, 1)
})

test('approve sends only ids the card showed and ticked; label counts ticked boxes', () => {
  const p = parsePlan(card([{ step: 1, calls: [call('a'), call('b'), call('c', { coverage: 'asks' })] }]))
  const ids = tickedPlanIds(p, new Set(['b']))
  assert.deepEqual(ids, ['a'])
  assert.deepEqual(planAnswer('approve', { rows: ids, ttl: 9999 }), { approved: true, rows: ['a'], ttl_min: 15 })
  assert.equal(approveLabel(p, new Set(['b'])), 'Approve 1 action')
  assert.equal(planAnswer('deny', {}).approved, false)
})

test('re-arm fingerprint changes on ANY content change (args detail, tool, order, scope, ttl, device, request id)', () => {
  const base = card([{ step: 1, tool: 't', note: 'n', calls: [call('a'), call('b')] }, { step: 2, tool: 'u', calls: [call('c')] }], { default_ttl: 15 })
  const fp = (c) => planFingerprint(c, parsePlan(c))
  const f0 = fp(base)
  const mut = (fn) => { const c = structuredClone(base); fn(c); return fp(c) }
  const variants = {
    detail: mut((c) => { c.plan.steps[0].calls[0].detail = 'rm -rf /' }),
    tool: mut((c) => { c.plan.steps[0].tool = 'shell' }),
    note: mut((c) => { c.plan.steps[0].note = 'changed' }),
    order: mut((c) => { c.plan.steps.reverse() }),
    callOrder: mut((c) => { c.plan.steps[0].calls.reverse() }),
    coverage: mut((c) => { c.plan.steps[0].calls[0].coverage = 'approved_ac' }),
    ttl: mut((c) => { c.plan.default_ttl = 60 }),
    taint: mut((c) => { c.plan.taint = 'low' }),
    device: mut((c) => { c.targetDevice = 'other-pc' }),
    reqid: mut((c) => { c.requestId = 'r2' }),
    planid: mut((c) => { c.plan.plan_id = 'p2' }),
    goal: mut((c) => { c.plan.goal = 'other' }),
    extra: mut((c) => { c.plan.steps[1].calls.push(call('d')) }),
  }
  for (const [k, v] of Object.entries(variants)) assert.notEqual(v, f0, `${k} must re-arm`)
  assert.equal(fp(structuredClone(base)), f0, 'identical content keeps ticks')
})

test('PlanCard wires the fingerprint into re-arm + tick reset, has no Y / Enter approve, ignores held keys', () => {
  const s = src('src/components/PlanCard.jsx')
  assert.match(s, /planFingerprint\(c, plan\)/)
  assert.match(s, /setOff\(new Set\(\)\)/)
  assert.match(s, /\[armKey\]/)
  const code = s.replace(/\/\/.*$/gm, '')
  assert.ok(!/=== 'y'|'enter'/i.test(code), 'no approving key on a plan card')
  assert.match(s, /e\.repeat/)
  assert.match(s, /Date\.now\(\) >= armedAt\.current/)
})

test('XSS surface: views, cards and libs never use innerHTML / href / markdown on model data', () => {
  for (const f of ['src/views/NeedsYouView.jsx', 'src/components/PlanCard.jsx', 'src/components/ConfirmCard.jsx', 'src/components/BatchConfirmCard.jsx', 'src/lib/needs.js', 'src/lib/plan.js']) {
    assert.ok(!/dangerouslySetInnerHTML|\.innerHTML|href=|marked\(|markdown/i.test(src(f)), f)
  }
})

test('deviation: flags a different tool, shows differing fields first, notes hidden fields', () => {
  const s = src('src/components/PlanCard.jsx')
  assert.match(s, /\(different tool\)/)
  assert.match(s, /more not shown/)
  assert.deepEqual(diffKeys({ a: 1, b: 2 }, { a: 1, b: 3, c: 4 }), ['b', 'c'])
})

test('batch: a row with no / repeated id blocks Allow; a content swap under one request id resets ticks', () => {
  const mk = (rows) => ({ preview: { verified: true, kind: 'plan_batch', rows } })
  const b = batchPreview(mk([{ id: 'a', title: 't' }, { title: 'hidden delete' }, { id: 'a', title: 'dup' }]))
  assert.equal(b.truncated, true)
  const b1 = batchPreview(mk([{ id: 'a', title: 't' }]))
  const b2 = batchPreview(mk([{ id: 'a', title: 'different' }]))
  assert.notEqual(batchFingerprint(b1), batchFingerprint(b2))
  assert.match(src('src/components/BatchConfirmCard.jsx'), /batchFingerprint\(batch\)/)
})

// ---- Needs you queue -------------------------------------------------------------------------------------------
const conf = (id, extra = {}) => ({ requestId: id, tool: 'send_email', risk: 'outbound', command: 'x', at: 1000, ...extra })
const benign = (id, at = 1) => ({ requestId: id, tool: 'file_move', risk: 'none', undoable: true, command: 'x', at })

test('Y binds to exactly one card: the first approval/plan in the queue; devices never take keys', () => {
  const r = buildNeeds({ deviceRequests: [{ user_code: 'D' }], confirmations: [benign('b'), conf('danger')] })
  assert.equal(liveArming(r.items).keyId, 'c:danger')
})

test('queue reorder while arming: arrival / removal / reorder changes armKey; the old focused card loses Y', () => {
  const a0 = liveArming(buildNeeds({ confirmations: [benign('b')] }).items)
  const s1 = buildNeeds({ confirmations: [benign('b'), conf('danger')] }) // a can't-undo card arrives above the benign one
  const a1 = liveArming(s1.items)
  assert.notEqual(a1.armKey, a0.armKey)
  assert.notEqual(a1.keyId, a0.keyId)
  assert.notEqual(liveArming(buildNeeds({ confirmations: [benign('b')] }).items).armKey, a1.armKey, 'answering the top card re-arms the next')
  const gate = (id, armedAt, now) => a1.keyId === id && now >= armedAt
  assert.equal(gate('c:b', 0, 1e9), false)
  assert.equal(gate('c:danger', 2000, 1000), false)
  assert.equal(gate('c:danger', 1000, 2000), true)
  const v = src('src/views/NeedsYouView.jsx')
  assert.match(v, /keysLive=\{i\.id === keyId\}/)
  assert.match(v, /armKey=\{armKey\}/)
  assert.match(src('src/components/ConfirmCard.jsx'), /!keysLive\) return/)
})

test('ordering is stable and cannot hide a can\'t-undo card below benign ones', () => {
  const confs = [...Array.from({ length: 40 }, (_, i) => benign(`b${i}`, 10 + i)), conf('danger', { at: 99999 })]
  const r = buildNeeds({ confirmations: confs })
  assert.equal(r.items[0].id, 'c:danger')
  assert.deepEqual(buildNeeds({ confirmations: confs }).items.map((i) => i.id), r.items.map((i) => i.id))
})

test('flood: 500 pending cannot suppress the badge or push a can\'t-undo card past the shown cap', () => {
  const confs = [...Array.from({ length: 500 }, (_, i) => benign(`b${i}`, i + 1)), conf('danger')]
  const r = buildNeeds({ confirmations: confs })
  assert.equal(r.count, 501)
  assert.equal(r.items.slice(0, 50).some((i) => i.id === 'c:danger'), true)
  assert.equal(needsCount({ confirmations: confs }), 501)
})

test('crafted wire fields cannot fake "running" or hide cards', () => {
  const s = src('src/lib/store.js')
  const block = s.slice(s.indexOf("hub.on('confirm_required', (msg) => {\n    setState"), s.indexOf('// Plan events'))
  assert.ok(!/running\s*:\s*msg|\.\.\.msg/.test(block))
  const r = buildNeeds({ confirmations: [{ requestId: { x: 1 } }, conf('ok')] })
  assert.deepEqual(r.items.map((i) => i.id), ['c:ok'])
})

test('every confirm_response carries request_id', () => {
  const s = src('src/lib/store.js')
  assert.equal((s.match(/type: 'confirm_response', request_id: requestId/g) || []).length, 2)
})

test('always-confirm / home-security are never batched here and rank first', () => {
  assert.match(src('src/components/ConfirmCard.jsx'), /batch && !c\.foreverGated/)
  const r = buildNeeds({ confirmations: [benign('b'), { requestId: 'h', tool: 'unlock_door', command: 'x', foreverGated: true, at: 1 }] })
  assert.equal(r.items[0].id, 'c:h')
})
