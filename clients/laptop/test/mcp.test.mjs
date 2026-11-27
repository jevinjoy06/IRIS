import test from 'node:test'
import assert from 'node:assert/strict'
import { gatingLabel, gatingTone, normalizeMcp, statusTone, toolSummary, trustLabel } from '../src/lib/mcp.js'

test('unknown gating fails closed to "asks"', () => {
  assert.equal(gatingLabel('auto'), 'auto')
  assert.equal(gatingLabel('blocked'), 'blocked')
  for (const g of ['asks', undefined, null, 'whatever', '']) assert.equal(gatingLabel(g), 'asks')
  assert.equal(gatingTone('asks'), 'warn')
})

test('status and trust labels', () => {
  assert.equal(statusTone('connected'), 'ok')
  assert.equal(statusTone('failed'), 'fail')
  assert.equal(statusTone('nonsense'), 'plain')
  assert.equal(trustLabel('trusted-readonly'), 'trusted (read-only)')
  assert.equal(trustLabel('anything-else'), 'untrusted')
})

test('normalizeMcp tolerates missing and partial payloads', () => {
  assert.deepEqual(normalizeMcp(null), { enabled: true, servers: [] })
  const n = normalizeMcp({ enabled: false, servers: [{ name: 'a', status: 'connected', tool_count: 2, tools: [{ gating: 'auto' }, { gating: 'asks' }] }] })
  assert.equal(n.enabled, false)
  assert.equal(n.servers[0].transport, 'stdio')
  assert.equal(toolSummary(n.servers[0]), '2 tools · 1 auto · 1 ask')
})
