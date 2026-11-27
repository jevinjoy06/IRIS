import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  decisionTone, egressText, inferCode, flowError, flowOutcome, formatCountdown, isReadOnly, localOnlyImpact, needsAttention,
  normalizeAudit, normalizeConnector, normalizeConnectors, normalizeStart, statusOf, stricterOptions, summarize, validatePastedUrl,
} from '../src/lib/connectors.js'

const google = {
  id: 'google', name: 'Google', provider: 'google', state: 'healthy', account: 'a@b.c',
  egress: { class: 'cloud', disclosure: 'Gmail text is sent to Google.' },
  capabilities: [
    { name: 'calendar', label: 'Calendar', read_scopes: ['r'], write_scopes: ['w'], read: true, write: true, write_granted: true },
    { name: 'mail', label: 'Mail', read_scopes: ['r'], write_scopes: [], read: true },
  ],
  tools: [{ name: 'google_list', cap: 'read', risk: 'auto' }, { name: 'google_create', cap: 'write', risk: 'ask' }, { name: 'x_unknown', cap: 'write', risk: 'bogus' }],
}

test('hub states map to UI statuses; unknown means not connected, local-only means blocked', () => {
  assert.equal(statusOf({ state: 'healthy' }), 'connected')
  assert.equal(statusOf({ state: 'needs_reconnect' }), 'needs_reconnect')
  assert.equal(statusOf({ state: 'blocked' }), 'blocked')
  assert.equal(statusOf({ state: 'disconnected' }), 'not_connected')
  assert.equal(statusOf({ state: 'healthy', enabled: false }), 'disabled')
  assert.equal(statusOf({ state: 'blocked', enabled: false }), 'blocked')
  assert.equal(statusOf({ state: 'wat' }), 'not_connected')
  assert.equal(statusOf({ connected: true }), 'connected')
  assert.equal(statusOf(null), 'not_connected')
})

test('normalizeConnectors tolerates garbage and orders the five known connectors first', () => {
  assert.deepEqual(normalizeConnectors(null), { localOnly: false, connectors: [] })
  assert.deepEqual(normalizeConnectors({ connectors: [null, 3, {}] }).connectors, [])
  const n = normalizeConnectors({ local_only: true, connectors: [{ id: 'zzz', name: 'Zed' }, { id: 'github' }, { id: 'google' }, { id: 'microsoft' }] })
  assert.equal(n.localOnly, true)
  assert.deepEqual(n.connectors.map((c) => c.id), ['google', 'microsoft', 'github', 'zzz'])
})

test('capabilities split read and write; a read-only capability has no write switch', () => {
  const c = normalizeConnector(google)
  assert.equal(c.capabilities[0].hasWrite, true)
  assert.equal(c.capabilities[0].write, true)
  assert.equal(c.capabilities[1].hasWrite, false)
  assert.equal(c.capabilities[1].write, false)
  assert.equal(isReadOnly(c), false)
  c.capabilities[0].write = false
  assert.equal(isReadOnly(c), true)
})

test('unknown tool policy fails closed to ask', () => {
  const c = normalizeConnector(google)
  assert.deepEqual(c.tools.map((t) => t.risk), ['auto', 'ask', 'ask'])
})

test('policies can only be tightened from the UI', () => {
  assert.deepEqual(stricterOptions('auto'), ['auto', 'ask', 'never'])
  assert.deepEqual(stricterOptions('ask'), ['ask', 'never'])
  assert.deepEqual(stricterOptions('never'), ['never'])
  assert.deepEqual(stricterOptions('weird'), ['ask', 'never'])
})

test('egress text states the model stays local; local connectors say nothing leaves', () => {
  const t = egressText(normalizeConnector(google))
  assert.match(t, /Gmail text is sent to Google\./)
  assert.match(t, /model runs locally/)
  assert.match(egressText(normalizeConnector({ id: 'notes', egress: { class: 'local' } })), /Nothing is sent/)
  assert.match(egressText(normalizeConnector({ id: 'x', egress: { class: 'cloud' } })), /Requests go to this service/)
})

test('needsAttention explains reconnect, slow and expiring sign-ins', () => {
  assert.match(needsAttention(normalizeConnector({ id: 'g', state: 'needs_reconnect' })), /Sign in again/)
  assert.equal(needsAttention(normalizeConnector({ id: 'g', state: 'needs_reconnect', last_error: 'revoked' })), 'revoked')
  assert.match(needsAttention(normalizeConnector({ id: 'g', state: 'healthy', expires_in_days: 1 })), /1 day\./)
  assert.equal(needsAttention(normalizeConnector({ id: 'g', state: 'healthy' })), null)
})

test('local-only impact lists the cloud connectors in use', () => {
  const list = normalizeConnectors({ connectors: [google, { id: 'ms', name: 'MS', state: 'disconnected', egress: { class: 'cloud', disclosure: 'x' } }, { id: 'notes', name: 'Notes', state: 'healthy', egress: { class: 'local' } }] }).connectors
  assert.deepEqual(localOnlyImpact(list), ['Google'])
  assert.deepEqual(summarize(list), { total: 3, connected: 2, attention: 0, blocked: 0 })
})

test('connect start normalisation', () => {
  const s = normalizeStart({ flow: 'device', user_code: 'ABCD-1234', url: 'https://x', expires_in: 600, interval: 0 })
  assert.equal(s.userCode, 'ABCD-1234')
  assert.equal(s.interval, 1)
  assert.equal(normalizeStart({ flow: 'nonsense' }).flow, 'none')
  assert.equal(normalizeStart(null).flow, 'none')
})

test('finish outcomes: done, pending, and every error state', () => {
  assert.equal(flowOutcome({ ok: true, data: { connected: true } }), 'done')
  assert.equal(flowOutcome({ ok: true, data: { status: 'pending' } }), 'pending')
  assert.equal(flowOutcome({ ok: false, status: 202, data: {} }), 'pending')
  assert.equal(flowOutcome({ ok: false, status: 400, data: { error: { code: 'consent_required' } } }).error.code, 'consent_required')
  assert.equal(flowOutcome({ ok: false, status: 400, data: { error: 'access_denied' } }).error.code, 'denied')
  assert.equal(flowOutcome({ ok: false, status: 400, data: { error: { code: 'admin_consent_required' } } }).error.code, 'admin_approval_required')
  assert.equal(flowOutcome({ ok: false, status: 400, data: { code: 'expired_token' } }).error.code, 'expired')
  assert.equal(flowOutcome({ ok: false, status: 0, error: 'Could not reach the hub.' }).error.code, 'unreachable')
  assert.equal(flowOutcome({ ok: false, status: 409, data: {} }).error.code, 'blocked')
  const generic = flowOutcome({ ok: false, status: 500, error: 'boom' }).error
  assert.equal(generic.body, 'boom')
  for (const k of ['consent_required', 'admin_approval_required', 'expired', 'denied', 'state_mismatch', 'blocked']) {
    const e = flowError(k)
    assert.ok(e.title && e.body && e.fix, k)
  }
})

test('countdown format', () => {
  assert.equal(formatCountdown(900), '15:00')
  assert.equal(formatCountdown(65), '1:05')
  assert.equal(formatCountdown(-4), '0:00')
})

test('pasted address validation: empty, junk, wrong host, no code, wrong state, provider error, ok', () => {
  assert.equal(validatePastedUrl('').ok, false)
  assert.equal(validatePastedUrl('hello').ok, false)
  assert.equal(validatePastedUrl('ftp://127.0.0.1/?code=1').ok, false)
  assert.match(validatePastedUrl('https://accounts.google.com/o/oauth2/auth?code=1').reason, /127\.0\.0\.1/)
  assert.match(validatePastedUrl('http://127.0.0.1:8123/cb?state=s').reason, /no sign-in code/)
  const bad = validatePastedUrl('http://127.0.0.1:8123/cb?code=1&state=other', 'mine')
  assert.equal(bad.ok, false)
  assert.equal(bad.code, 'state_mismatch')
  assert.equal(validatePastedUrl('http://127.0.0.1:8123/cb?code=1&state=mine', 'mine').ok, true)
  assert.equal(validatePastedUrl('  http://localhost:9/cb?code=1  ').ok, true)
  assert.equal(validatePastedUrl('http://127.0.0.1:8123/cb?error=access_denied').error, 'access_denied')
})

test('audit normalisation', () => {
  assert.deepEqual(normalizeAudit(null), [])
  const a = normalizeAudit({ entries: [null, { ts: 5, connector: 'g', tool: 't', cap: 'write', decision: 'DENY' }, { connector: 'g' }] })
  assert.equal(a.length, 2)
  assert.equal(a[0].decision, 'deny')
  assert.equal(a[1].cap, 'read')
  assert.equal(decisionTone('deny'), 'fail')
  assert.equal(decisionTone('approved'), 'warn')
  assert.equal(decisionTone('allow'), 'plain')
})

test('the real describe() shape from the hub: capability lists, egress_text, health, blocked_reason, unix seconds', () => {
  const c = normalizeConnector({
    id: 'google', name: 'Google', provider: 'google', state: 'blocked', connected: true, enabled: true,
    blocked_reason: 'Local-only mode is on.', egress: { class: 'cloud', disclosure: 'x' }, egress_text: 'Sends to google: Gmail text. The model itself runs locally.',
    capabilities: [{ name: 'calendar', label: 'Calendar', read_scopes: ['r'], write_scopes: ['w'] }, { name: 'mail', read_scopes: ['r'], write_scopes: [] }],
    capabilities_granted: ['calendar'], write_capabilities: ['calendar'],
    health: { state: 'healthy', last_ok: 1760000000, last_error: 'boom' },
  })
  assert.equal(c.status, 'blocked')
  assert.equal(c.blockedReason, 'Local-only mode is on.')
  assert.equal(egressText(c), 'Sends to google: Gmail text. The model itself runs locally.')
  assert.equal(c.lastOk, 1760000000000)
  assert.equal(c.lastError, 'boom')
  assert.deepEqual(c.capabilities.map((x) => [x.name, x.read, x.write, x.hasWrite]), [['calendar', true, true, true], ['mail', false, false, false]])
})

test('hub failure messages without codes are recognised by meaning', () => {
  assert.equal(inferCode('Your organisation needs an administrator to approve this app'), 'admin_approval_required')
  assert.equal(inferCode('The sign-in expired before it was completed.'), 'expired')
  assert.equal(inferCode('Access was denied on the provider page.'), 'denied')
  assert.equal(inferCode('The consent screen was closed'), 'consent_required')
  assert.equal(inferCode('state does not match'), 'state_mismatch')
  assert.equal(inferCode('something else entirely'), '')
  const e = flowOutcome({ ok: false, status: 400, data: { connected: false, pending: false, error: 'Access was denied on the provider page.' } })
  assert.equal(e.error.code, 'denied')
})

test('real finish responses: 202 pending, success is the described connector, ok-but-not-connected is an error', () => {
  assert.equal(flowOutcome({ ok: false, status: 202, data: { connected: false, pending: true, error: 'authorization pending' } }), 'pending')
  assert.equal(flowOutcome({ ok: true, status: 200, data: { id: 'google', connected: true, state: 'healthy' } }), 'done')
  assert.equal(flowOutcome({ ok: true, status: 200, data: { id: 'google', connected: false, state: 'connecting' } }), 'pending')
  assert.equal(flowOutcome({ ok: true, status: 200, data: { id: 'google', connected: false, state: 'disconnected' } }).error.code, 'error')
})

test('audit rows use unix seconds and uppercase decisions', () => {
  const [a] = normalizeAudit({ entries: [{ ts: 1760000000.5, connector: 'g', tool: 't', cap: 'write', decision: 'ASK' }] })
  assert.equal(a.ts, 1760000000500)
  assert.equal(a.decision, 'ask')
})
