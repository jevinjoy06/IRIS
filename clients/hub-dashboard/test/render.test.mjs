// Worst-case data through the real React components (server-rendered via Vite, no DOM or extra deps).
import test, { before, after } from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import path from 'node:path'
import { createServer } from 'vite'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
let vite
let C
before(async () => {
  vite = await createServer({ root, logLevel: 'silent', server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom', plugins: [] })
  C = {
    Telemetry: (await vite.ssrLoadModule('/src/components/TelemetryView.jsx')).default,
    Settings: (await vite.ssrLoadModule('/src/components/SettingsView.jsx')).default,
    Chat: (await vite.ssrLoadModule('/src/components/ChatDrawer.jsx')).default,
    Memory: (await vite.ssrLoadModule('/src/components/MemoryView.jsx')).default,
  }
})
after(() => vite.close())
const h = (c, p) => renderToStaticMarkup(React.createElement(c, p))

const LONG = 'x'.repeat(5000)
const system = (over = {}) => ({ ok: true, hostname: 'h', os: 'Windows', os_version: '11', cpu_percent: 12.5, ram_percent: 40, disk_percent: 70, ram_used_gb: 8, ram_total_gb: 16, gpu: null, ...over })

test('telemetry: empty history, no GPU, null readings do not throw or print NaN', () => {
  const html = h(C.Telemetry, { system: system({ cpu_percent: null, ram_used_gb: undefined, disk_percent: 'n/a' }), status: null, history: { cpu: [], ram: [], disk: [], gpu: [] } })
  assert.ok(!/NaN|undefined|null/.test(html), html.match(/.{20}(NaN|undefined|null).{20}/)?.[0])
  assert.match(html, /no NVIDIA GPU detected/)
})

test('telemetry: waiting state before first reading', () => {
  assert.match(h(C.Telemetry, { system: null, status: null, history: {} }), /waiting for first reading/)
})

test('telemetry: huge counts, giant host/model/GPU names, non-Latin text', () => {
  const html = h(C.Telemetry, {
    system: system({ hostname: '東京-サーバー-' + LONG, os_version: '🪟'.repeat(50), gpu: { name: LONG, utilization_percent: 150, vram_used_mb: 1e12, vram_total_mb: 1e13, temperature_c: null } }),
    status: { model: 'モデル-' + LONG, connected_clients: 123456789 },
    history: { cpu: [1, 2, 3], ram: [], disk: [], gpu: [5, 150, -20] },
  })
  assert.ok(html.includes("123M clients connected"))
  assert.match(html, /東京/)
  assert.match(html, /break-words/) // long host/GPU names wrap instead of blowing the layout out
  assert.match(html, /minmax\(0,1fr\)/)
})

test('telemetry: exactly one client is singular', () => {
  assert.match(h(C.Telemetry, { system: system(), status: { connected_clients: 1 }, history: { cpu: [], ram: [], disk: [], gpu: [] } }), /1 client connected/)
})

test('settings: missing status shows dashes', () => {
  const html = h(C.Settings, { status: null })
  assert.equal(html.split("—</dd>").length - 1, 2)
})

test('chat: long unbroken words and non-Latin text wrap; error bubble; empty list', () => {
  const messages = [
    { id: '1', role: 'user', text: LONG },
    { id: '2', role: 'assistant', text: 'こんにちは世界 مرحبا', error: true },
    { id: '3', role: 'tool', text: LONG },
  ]
  const html = h(C.Chat, { open: true, onClose() {}, connected: true, sending: false, messages, send() {} })
  assert.match(html, /overflow-wrap:anywhere/)
  assert.match(html, /break-all/)
  assert.match(html, /こんにちは世界/)
  assert.doesNotThrow(() => h(C.Chat, { open: false, onClose() {}, connected: false, sending: false, messages: [], send() {} }))
})

test('chat: disconnected input says connecting and is disabled', () => {
  const html = h(C.Chat, { open: true, onClose() {}, connected: false, sending: false, messages: [], send() {} })
  assert.match(html, /placeholder="connecting…"/)
  assert.match(html, /disabled/)
})

test('memory: first render is the loading state (no crash with a token provider)', () => {
  assert.match(h(C.Memory, { hubHttp: 'http://localhost:1', tokens: null }), /loading facts/)
})
