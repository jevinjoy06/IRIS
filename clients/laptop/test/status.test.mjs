import test from 'node:test'
import assert from 'node:assert/strict'
import { ollamaHealth, copyableFix, gpuBusy, summarize } from '../src/lib/status.js'

const FIX =
  "Restart Ollama: in PowerShell run  Stop-Process -Name 'ollama app','ollama' -Force ; Start-Process \"$env:LOCALAPPDATA\\Programs\\Ollama\\ollama app.exe\"  (if http://localhost:11434 still does not answer, run  ollama serve  in a terminal), then check with  ollama ps ."

test('ollamaHealth: ok, degraded, stalled, unknown, down', () => {
  assert.equal(ollamaHealth({ ollama: { status: 'ok' } }).level, 'ok')
  const d = ollamaHealth({ ollama: { status: 'degraded', reason: 'canary timed out', fix: FIX, stalled_models: [] } })
  assert.equal(d.level, 'degraded')
  assert.equal(d.fix, FIX)
  assert.match(d.detail, /canary/)
  const s = ollamaHealth({ ollama: { status: 'ok', stalled_models: ['gpt-oss:20b'], fix: FIX } })
  assert.equal(s.level, 'degraded')
  assert.match(s.label, /stalled \(gpt-oss:20b\)/)
  assert.equal(ollamaHealth({}).level, 'unknown')
  assert.equal(ollamaHealth(null).level, 'unknown')
  assert.equal(ollamaHealth({}, false).level, 'down')
  assert.deepEqual(ollamaHealth({ ollama: { status: 'degraded', stalled_models: [1, 'a'] } }).stalled, ['a'])
})

test('copyableFix extracts the PowerShell command, falls back to full text', () => {
  const c = copyableFix(FIX)
  assert.ok(c.startsWith('Stop-Process -Name'))
  assert.ok(c.endsWith('ollama app.exe"'))
  assert.equal(copyableFix('Do the thing'), 'Do the thing')
  assert.equal(copyableFix(null), '')
})

test('gpuBusy', () => {
  assert.equal(gpuBusy(null), null)
  assert.deepEqual(gpuBusy({ gpu: { utilization_percent: 71.4, name: 'RTX' } }), { pct: 71, busy: true, name: 'RTX' })
  assert.equal(gpuBusy({ gpu: { utilization_percent: 10 } }).busy, false)
})

test('summarize tone follows connection then ollama', () => {
  const base = { status: { model: 'm', ollama: { status: 'ok' } }, devices: [{}, {}], unread: 3 }
  assert.equal(summarize({ ...base, connected: true }).tone, 'ok')
  assert.equal(summarize({ ...base, connected: false }).tone, 'down')
  assert.equal(summarize({ ...base, connected: true, status: { model: 'm', ollama: { status: 'degraded' } } }).tone, 'warn')
  const s = summarize({ ...base, connected: true })
  assert.equal(s.online, 2)
  assert.equal(s.unread, 3)
  assert.equal(s.model, 'm')
})
