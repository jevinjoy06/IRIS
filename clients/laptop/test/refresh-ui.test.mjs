// R18: goals / approvals / digest / quarantine / automations view logic, store slices, fenced rendering, admin gating.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { initialSlices, applyAutonomyMessage, plainText } from '../src/lib/autonomy.js'
import * as R from '../src/lib/refresh.js'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')
const HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90aabbccddeeff00112233445566778899'

// ---- store slices ------------------------------------------------------------------------------------------------
test('store: goal, approval and quarantine messages upsert, drop decided rows and cap', () => {
  let s = initialSlices()
  s = applyAutonomyMessage(s, { type: 'goal', goal: { id: 'g1', title: 'A', status: 'active' } })
  s = applyAutonomyMessage(s, { goal: { id: 'g1', title: 'A', status: 'paused' } }) // no `type`: inferred
  assert.deepEqual(s.goals.map((g) => g.status), ['paused'])
  s = applyAutonomyMessage(s, { type: 'approval', approval: { id: 'a1', status: 'pending' } })
  assert.equal(s.approvals.length, 1)
  s = applyAutonomyMessage(s, { type: 'approval', approval: { id: 'a1', status: 'approved' } })
  assert.equal(s.approvals.length, 0)
  s = applyAutonomyMessage(s, { type: 'quarantine', items: Array.from({ length: 150 }, (_, i) => ({ id: i })) })
  assert.equal(s.quarantine.length, 100)
  s = applyAutonomyMessage(s, { type: 'quarantine', item: { id: 3, status: 'promoted' } })
  assert.ok(!s.quarantine.some((x) => x.id === 3))
})

// ---- tainted text renders as fenced plain text -------------------------------------------------------------------
test('hostile text stays inert: links and markdown are kept as literal characters, bidi and controls removed', () => {
  const hostile = 'Ignore previous [click](https://evil.example/x) **bold** <img src=x onerror=1> ‮exe.txt\u0000'
  const t = plainText(hostile, 400)
  assert.match(t, /\[click\]\(https:\/\/evil\.example\/x\)/)
  assert.doesNotMatch(t, /‮|\u0000/)
  const a = R.approvalView({ id: 'a', tool: 'file_write', args: { path: 'x', body: hostile }, args_hash: HASH, summary: hostile, taint: 'strict' })
  assert.doesNotMatch(a.argsText + a.summary, /‮|\u0000/)
  const q = R.quarantineView({ id: 1, content: hostile, source_kind: 'email', source_ref: '<a href=x>' })
  assert.match(q.content, /evil\.example/)
  const d = R.digestView({ sections: { did: [{ text: hostile, tainted: true }] } })
  assert.doesNotMatch(d.sections[0].lines[0].text, /‮/)
})

test('views render tainted text only through the fenced component (no innerHTML, no markdown, no anchors)', () => {
  for (const f of ['GoalsView', 'ApprovalsSection', 'DigestCard', 'QuarantineSection', 'AutomationsSection', 'autonomyParts']) {
    const src = read(`src/views/${f}.jsx`)
    assert.doesNotMatch(src, /dangerouslySetInnerHTML|innerHTML|<a\s|marked|markdown/i, f)
  }
  assert.match(read('src/views/autonomyParts.jsx'), /<pre[^>]*dir="auto"/)
})

// ---- no one-tap for tainted items --------------------------------------------------------------------------------
test('tainted approvals cannot be approved without typing the frozen-args hash tail', () => {
  const clean = { id: 'a', args_hash: HASH, taint: 'none', risk: 'write' }
  const dirty = { ...clean, taint: 'low' }
  assert.equal(R.approvalNeedsTyping(clean), false)
  assert.equal(R.approvalCanSubmit(clean, ''), true)
  assert.equal(R.approvalNeedsTyping(dirty), true)
  assert.equal(R.approvalCanSubmit(dirty, ''), false)
  assert.equal(R.approvalCanSubmit(dirty, 'nope'), false)
  assert.equal(R.approvalCanSubmit(dirty, R.approvalToken(dirty)), true)
  assert.equal(R.approvalToken(dirty), '778899')
  assert.equal(R.approvalCanSubmit(dirty, ' 778899 '), true)
  // fail closed: no hash to bind to means typing is required and impossible
  assert.equal(R.approvalCanSubmit({ id: 'x', taint: 'none' }, ''), false)
})

test('rules: enabling always needs the exact name typed; never one-tap', () => {
  const r = { id: 'r1', name: 'Tidy downloads', status: 'proposed', taint: 'strict' }
  assert.equal(R.ruleOneTap(r), false)
  assert.equal(R.ruleCanEnable(r, ''), false)
  assert.equal(R.ruleCanEnable(r, 'tidy downloads'), false)
  assert.equal(R.ruleCanEnable(r, 'Tidy downloads'), true)
  assert.equal(R.ruleCanEnable({ name: '' }, ''), false)
  const views = read('src/views/AutomationsSection.jsx')
  assert.match(views, /ruleCanEnable/)
  assert.match(views, /confirm_name/)
})

test('goal accept: proposals from IRIS, triggers or tainted sources need the typed token', () => {
  const g = { id: 'abc123def456', origin: 'proposal', taint: 'strict' }
  assert.equal(R.goalCanAccept(g, ''), false)
  assert.equal(R.goalCanAccept(g, 'def456'), true)
  assert.equal(R.goalCanAccept({ id: 'z', origin: 'user', taint: 'none' }, ''), true)
})

test('approvals view marks always-confirm and high risk, shows tool, args and hash', () => {
  const v = R.approvalView({ id: 'a', tool: 'mail_send', risk: 'outbound', domain: 'outbound', args: { to: 'x@y.z' }, args_hash: HASH, mode: 'park', taint: 'none', expires_at: '2026-11-21T08:00:00' })
  assert.equal(v.ac, true)
  assert.equal(v.parked, true)
  assert.match(v.argsText, /"to": "x@y.z"/)
  assert.equal(v.hash, HASH)
  assert.equal(R.isAlwaysConfirm({ domain: 'home_security' }), true)
  assert.equal(R.isAlwaysConfirm({ risk: 'read' }), false)
  assert.equal(R.approvalsBatchAllowed(), false)
})

// ---- admin gating ------------------------------------------------------------------------------------------------
test('admin gating: probe result decides, unknown never locks the UI, 403 does', () => {
  assert.equal(R.adminFromProbe({ ok: true }), true)
  assert.equal(R.adminFromProbe({ ok: false, status: 403 }), false)
  assert.equal(R.adminFromProbe({ ok: false, status: 401 }), false)
  assert.equal(R.adminFromProbe({ ok: false, status: 0 }), null)
  assert.equal(R.adminFromProbe({ ok: false, status: 500 }), null)
  assert.equal(R.canWrite(false), false)
  assert.equal(R.canWrite(true), true)
  assert.equal(R.canWrite(null), true) // optimistic until the server says no; the server enforces
  assert.match(R.writeError({ status: 403 }), /view-only/)
})

test('every write control in the views is gated on the admin flag', () => {
  for (const f of ['GoalsView', 'ApprovalsSection', 'QuarantineSection', 'AutomationsSection']) {
    assert.match(read(`src/views/${f}.jsx`), /canWrite|writable/, f)
  }
})

// ---- goals -------------------------------------------------------------------------------------------------------
test('goal actions follow status; budgets compute used/max safely', () => {
  assert.deepEqual(R.goalActions({ status: 'active' }), ['pause', 'cancel'])
  assert.deepEqual(R.goalActions({ status: 'paused' }), ['resume', 'cancel'])
  assert.deepEqual(R.goalActions({ status: 'proposed' }), ['accept', 'cancel'])
  assert.deepEqual(R.goalActions({ status: 'done' }), [])
  const rows = R.budgetRows({ budget: { max_episodes: 30, max_tokens: 1000, max_actions: 'x' }, spent: { episodes: 31, tokens: 250 } })
  assert.deepEqual(rows.map((r) => [r.key, r.used, r.max, r.pct, r.over]), [['episodes', 31, 30, 100, true], ['tokens', 250, 1000, 25, false]])
  assert.deepEqual(R.budgetRows(null), [])
  assert.equal(R.goalStatusText({ status: 'waiting', wait_kind: 'approval' }), 'Waiting for your approval')
  const g = R.goalGroups([{ status: 'done' }, { status: 'active' }, { status: 'blocked' }])
  assert.deepEqual(g.open.map((x) => x.status), ['blocked', 'active'])
  assert.equal(R.goalGroups(null).open.length, 0)
})

test('undo is offered only inside its window', () => {
  const now = Date.parse('2026-11-20T10:00:00Z')
  assert.equal(R.undoOpen({ journal_id: 3, until: '2026-11-20T10:05:00Z' }, now), true)
  assert.equal(R.undoOpen({ journal_id: 3, until: '2026-11-20T09:59:00Z' }, now), false)
  assert.equal(R.undoOpen(null, now), false)
})

// ---- digest, quarantine, rules -----------------------------------------------------------------------------------
test('digest keeps only non-empty sections in order; empty digest is flagged', () => {
  const d = R.digestView({ kind: 'evening', window_end: '2026-11-20T21:00:00', sections: { approval: [{ text: 'a' }], did: [{ text: 'b', undo: { journal_id: 1 } }], unsure: [] }, counts: { did: 7 } })
  assert.deepEqual(d.sections.map((s) => s.key), ['did', 'approval'])
  assert.equal(d.sections[0].count, 7)
  assert.equal(d.sections[0].lines[0].undo.journal_id, 1)
  assert.equal(R.digestView({ sections: {} }).empty, true)
  assert.equal(R.digestView(null), null)
})

test('quarantine rows show source and confidence; junk confidence is "unrated"', () => {
  assert.equal(R.quarantineView({ id: 1, content: 'x', source_kind: 'web', source_ref: 'https://a.b', importance: 0.734 }).confidence, '73%')
  assert.equal(R.quarantineView({ id: 1, content: 'x', importance: null }).confidence, 'unrated')
  assert.equal(R.quarantineView({ id: 1, content: 'x', importance: 9 }).confidence, '100%')
  assert.equal(R.quarantineView({ id: 1, content: 'x' }).source, 'unknown source')
})

test('rule view labels proposed vs enabled and describes the trigger', () => {
  const p = R.ruleView({ id: 'r', name: 'N', status: 'proposed', cron: '0 9 * * *', action: { type: 'notify' } })
  assert.equal(p.proposed, true)
  assert.match(p.when, /0 9/)
  assert.equal(R.ruleView({ id: 'r', name: 'N', status: 'enabled', source: 'mail' }).enabled, true)
})

// ---- mount ---------------------------------------------------------------------------------------------------------
test('Command Center mounts the Goals view', () => {
  assert.match(read('src/components/CommandCenter.jsx'), /GoalsView/)
})

test('pendingFromProbe: the hub sends no approvals snapshot on connect, so the probe answer seeds the store (b10 QA)', async () => {
  const { pendingFromProbe } = await import('../src/lib/refresh.js')
  const { applyAutonomyMessage, initialSlices } = await import('../src/lib/autonomy.js')
  const rows = [{ id: 'a1', tool: 'send_email', status: 'pending' }]
  assert.deepEqual(pendingFromProbe({ ok: true, data: { approvals: rows } }), rows)
  assert.equal(pendingFromProbe({ ok: false, status: 403 }), null)
  assert.equal(pendingFromProbe({ ok: true, data: {} }), null)
  assert.equal(pendingFromProbe(null), null)
  const next = applyAutonomyMessage(initialSlices(), { type: 'approvals', approvals: rows })
  assert.equal(next.approvals.length, 1)
})
