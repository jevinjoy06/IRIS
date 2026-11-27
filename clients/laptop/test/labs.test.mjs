// V1-02: Labs views are hidden and not routable while the switch is off; the view list matches the hub manifest.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { LABS_VIEWS, isHiddenByLabs, labsState, resolveView, visibleNav } from '../src/lib/labs.js'

const NAV = [['today'], ['tasks'], ['live'], ['scenes'], ['assignments'], ['courses'], ['cards'], ['settings']]

test('off: labs views are not in the nav and not routable', () => {
  assert.deepEqual(visibleNav(NAV, false).map((n) => n[0]), ['today', 'tasks', 'settings'])
  assert.equal(resolveView(NAV, 'live', false)[0], 'today')      // falls back, never renders the hidden view
  assert.equal(resolveView(NAV, 'tasks', false)[0], 'tasks')
})

test('on: everything is visible and routable', () => {
  assert.equal(visibleNav(NAV, true).length, NAV.length)
  assert.equal(resolveView(NAV, 'courses', true)[0], 'courses')
})

test('state: loading hides, an older hub without the endpoint shows everything', () => {
  assert.equal(labsState(null).enabled, false)
  assert.equal(labsState({ data: null }).enabled, false)
  assert.deepEqual(labsState({ missing: true }), { enabled: true, features: [], known: false })
  assert.deepEqual(labsState({ data: { enabled: false, features: [{ id: 'x' }] } }), { enabled: false, features: [{ id: 'x' }], known: true })
  assert.equal(labsState({ data: { enabled: 'yes' } }).enabled, false)   // only a real true counts
})

test('only listed ids are hidden', () => {
  assert.ok(isHiddenByLabs('live', false) && !isHiddenByLabs('live', true) && !isHiddenByLabs('today', false))
})

test('the view list equals the hub manifest (fixture generated from hub/labs.py)', () => {
  const fx = JSON.parse(fs.readFileSync(new URL('./fixtures_labs_manifest.json', import.meta.url), 'utf8'))
  assert.deepEqual(LABS_VIEWS, fx.views)
})
