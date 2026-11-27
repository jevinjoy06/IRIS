// Security round 4 (A1-A4): token exposure, CSP, IPC sender validation, set-mode keys, onboarding model name.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const require = createRequire(import.meta.url)
const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..')
const { rendererConfig } = require('../electron/lib/config.js')
const { buildPageCsp, buildHubCsp, applyHubCsp } = require('../electron/lib/csp.js')
const { isTrustedEvent, guardIpc } = require('../electron/lib/ipcguard.js')
const { sameApp } = require('../electron/lib/navguard.js')
const { validModelName, validMode } = require('../electron/lib/validate.js')

// ---- A1 ------------------------------------------------------------------------------------
test('A1: rendererConfig never carries the owner token', () => {
  const cfg = { hub_url: 'ws://h:7865/ws', hub_token: 'x'.repeat(40), role: 'remote' }
  const out = rendererConfig(cfg, 'host')
  assert.equal('hubToken' in out, false)
  assert.equal(JSON.stringify(out).includes('x'.repeat(40)), false)
  assert.equal(out.hasToken, true)
  assert.equal(rendererConfig({ hub_url: 'ws://h/ws' }, 'host').hasToken, false)
})

test('A1: preload does not expose a token field', () => {
  const src = fs.readFileSync(path.join(ROOT, 'electron/preload.js'), 'utf8')
  assert.doesNotMatch(src, /hubToken\s*:\s*config\.hubToken/)
})

test('A1: built CSP has no unsafe-inline script-src; runtime CSP pins connect-src to the hub origin', () => {
  assert.match(buildPageCsp(), /script-src 'self';/) // the full directive audit is in test/csp.test.mjs
  const csp = buildHubCsp('wss://hub.example.ts.net:7865/ws')
  assert.match(csp, /connect-src 'self' wss:\/\/hub\.example\.ts\.net:7865 https:\/\/hub\.example\.ts\.net:7865/)
  assert.doesNotMatch(csp, /connect-src[^;]*\s(ws:|wss:|http:|https:)(\s|;|$)/)
  assert.match(csp, /object-src 'none'/)
  assert.equal(buildHubCsp('file:///etc/passwd'), null)
  assert.equal(buildHubCsp('garbage'), null)
})

test('A1: applyHubCsp appends (does not replace) the CSP header', () => {
  let handler
  const session = { webRequest: { onHeadersReceived: (fn) => { handler = fn } } }
  assert.equal(applyHubCsp(session, 'ws://localhost:7865/ws'), true)
  let out
  handler({ responseHeaders: { 'content-security-policy': ['default-src self'] } }, (r) => { out = r })
  assert.equal(out.responseHeaders['content-security-policy'].length, 2)
})

// ---- A2 ------------------------------------------------------------------------------------
const mkEvent = (url, { sub = false, id = 1 } = {}) => {
  const main = { url }
  const sender = { id, mainFrame: main, isDestroyed: () => false }
  return { sender, senderFrame: sub ? { url } : main }
}
const allowUrl = (u) => sameApp(u, { isDev: false, indexUrl: 'file:///app/dist/index.html' })

test('A2: only the app page in its main frame is trusted', () => {
  assert.equal(isTrustedEvent(mkEvent('file:///app/dist/index.html'), { allowUrl }), true)
  assert.equal(isTrustedEvent(mkEvent('https://evil.example/'), { allowUrl }), false)
  assert.equal(isTrustedEvent(mkEvent('file:///app/dist/index.html', { sub: true }), { allowUrl }), false)
  assert.equal(isTrustedEvent({ sender: {}, senderFrame: null }, { allowUrl }), false)
  assert.equal(isTrustedEvent(mkEvent('file:///app/dist/index.html', { id: 2 }), { allowUrl, webContents: () => ({ id: 1, isDestroyed: () => false }) }), false)
})

test('A2: guarded handlers do nothing for an untrusted sender', async () => {
  const handlers = new Map()
  const ons = new Map()
  const ipc = { handle: (c, f) => handlers.set(c, f), on: (c, f) => ons.set(c, f), removeHandler() {} }
  let ran = 0
  const g = guardIpc(ipc, (e) => isTrustedEvent(e, { allowUrl }))
  g.handle('iris:oauth-token', () => { ran++; return { token: 't' } })
  g.on('iris:get-config', (e) => { ran++; e.returnValue = { a: 1 } })
  assert.throws(() => handlers.get('iris:oauth-token')(mkEvent('https://evil/')), /untrusted/)
  const e = mkEvent('https://evil/')
  ons.get('iris:get-config')(e)
  assert.equal(e.returnValue, null)
  assert.equal(ran, 0)
  assert.deepEqual(handlers.get('iris:oauth-token')(mkEvent('file:///app/dist/index.html')), { token: 't' })
})

test('A2: every ipcMain registration in the app goes through guardIpc', () => {
  for (const f of ['electron/main.js', 'electron/shell.js', 'electron/lib/quickcapture.js']) {
    const src = fs.readFileSync(path.join(ROOT, f), 'utf8')
    const bare = src.split('\n').filter((l) => /\bipcMain\.(handle|on|once)\(/.test(l))
    assert.deepEqual(bare, [], `${f} registers a bare ipcMain listener`)
  }
})

// ---- A3 / A4 -------------------------------------------------------------------------------
test('A3: set-mode only accepts the two real modes', () => {
  for (const bad of ['__proto__', 'constructor', 'prototype', 'toString', 'hasOwnProperty', '', null, undefined, {}, 5]) {
    assert.equal(validMode(bad), false, String(bad))
  }
  assert.equal(validMode('ambient'), true)
  assert.equal(validMode('command'), true)
})

test('A4: onboarding pull model names are validated', () => {
  for (const ok of ['qwen3:8b', 'llama3.1:8b-instruct-q4_K_M', 'hf.co/user/repo:Q4_K_M', 'gemma3']) assert.equal(validModelName(ok), true, ok)
  for (const bad of ['--help', '-x', '', ' a', 'a b', 'a;b', 'a&b', '../x', 'a'.repeat(101), null, 5, 'a\nb', '$(x)']) assert.equal(validModelName(bad), false, String(bad))
})
