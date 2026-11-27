// The renderer must never navigate away from IRIS's own UI (its preload bridge exposes tokens).
import test from 'node:test'
import assert from 'node:assert/strict'
import path from 'node:path'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { guardWindow, sameApp, externalHttp } = require('../electron/lib/navguard.js')

function fakeContents() {
  const handlers = {}
  return {
    handlers,
    openHandler: null,
    setWindowOpenHandler(fn) {
      this.openHandler = fn
    },
    on(ev, fn) {
      handlers[ev] = fn
    },
  }
}

const indexPath = path.resolve('dist', 'index.html')

test('window.open is always denied; http(s) goes to the OS browser, others vanish', () => {
  const wc = fakeContents()
  const opened = []
  guardWindow(wc, { isDev: false, indexPath, openExternal: (u) => opened.push(u) })
  assert.deepEqual(wc.openHandler({ url: 'https://example.com/x' }), { action: 'deny' })
  assert.deepEqual(wc.openHandler({ url: 'file:///C:/Windows/system32/calc.exe' }), { action: 'deny' })
  assert.deepEqual(wc.openHandler({ url: 'javascript:alert(1)' }), { action: 'deny' })
  assert.deepEqual(opened, ['https://example.com/x'])
})

test('will-navigate: only the app page itself is allowed', () => {
  const wc = fakeContents()
  const opened = []
  guardWindow(wc, { isDev: false, indexPath, openExternal: (u) => opened.push(u) })
  const nav = (url) => {
    let prevented = false
    wc.handlers['will-navigate']({ preventDefault: () => (prevented = true) }, url)
    return prevented
  }
  assert.equal(nav(new URL('file:///' + indexPath.replace(/\\/g, '/')).href), false)
  assert.equal(nav('https://evil.example/'), true)
  assert.equal(nav('file:///C:/other.html'), true)
  assert.equal(nav('http://localhost:5173/'), true) // dev origin is not trusted in a packaged build
  assert.deepEqual(opened, ['https://evil.example/', 'http://localhost:5173/'])
})

test('dev mode trusts only the vite origin', () => {
  assert.equal(sameApp('http://localhost:5173/', { isDev: true }), true)
  assert.equal(sameApp('http://localhost:5174/', { isDev: true }), false)
  assert.equal(sameApp('http://localhost.evil.com:5173/', { isDev: true }), false)
})

test('external links with credentials or odd schemes are refused', () => {
  assert.equal(externalHttp('https://a.example/'), true)
  assert.equal(externalHttp('https://u:p@a.example/'), false)
  assert.equal(externalHttp('ms-msdt:/id'), false)
  assert.equal(externalHttp('not a url'), false)
})

test('every renderer permission request and check is denied', async () => {
  const { denyPermissions } = require('../electron/lib/navguard.js')
  let req, chk, dev
  denyPermissions({
    setPermissionRequestHandler: (f) => (req = f),
    setPermissionCheckHandler: (f) => (chk = f),
    setDevicePermissionHandler: (f) => (dev = f),
  })
  for (const p of ['media', 'geolocation', 'notifications', 'clipboard-read', 'openExternal']) {
    assert.equal(await new Promise((r) => req({}, p, r)), false)
    assert.equal(chk({}, p), false)
  }
  assert.equal(dev({}), false)
  denyPermissions(null) // no session: no throw
})
