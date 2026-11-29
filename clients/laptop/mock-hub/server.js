#!/usr/bin/env node
// Mock IRIS hub for UI development and screenshots.
// Implements the WebSocket contract from docs/plans/2026-11-17-iris-autonomy-design.md
// plus the REST additions, driven by a scripted scenario:
//
//   user message -> thinking -> task_started -> plan -> steps (one failure, one
//   recovery) -> confirm_required (outbound) + proactive card -> speaking ->
//   tokens -> done -> audio -> task_finished -> idle
//
// Usage:  node mock-hub/server.js            (port 7865, or PORT)
//         MOCK_SPEED=2 node ...              (2x faster scripted timing)
//         MOCK_TOKEN=secret node ...         (require auth frame / ?token= / Bearer)
//         POST /__mock/card                  (broadcast any proactive card JSON, e.g. a play card)
//         POST /__mock/approval              (unattended-task confirmation as a proactive card: Approve/Deny)
//         POST /__mock/confirm_task          (a taint-gated confirm_required offering scopes ['once','task'])
//         GET  /__mock/confirms              (confirm_response frames received: {request_id, approved, scope?})
//         GET  /__mock/actions               (proactive_action frames received so far)
//         POST /__mock/outcome?kind=done|partial|declined|failed|cancelled|timed_out  (a short task that ends that way)
//         POST /__mock/scenario?name=ok|ollama_down|model_missing|google_off|google_expired|no_voice  (first-run / error states)
//         POST /__mock/connectors?name=...   connector presets; see mock-hub/connectors.js (also /__mock/connect_mode, /__mock/confirm_connector)
//         POST /__mock/run                   (run the scenario without a client message)
const http = require('http')
const makeExtras = require('./extras')
const makeConnectors = require('./connectors')
const makeToday = require('./today')
const makeSkills = require('./skills')
const makeAutonomy = require('./autonomy')
const { WebSocketServer } = require('ws')
const logData = require('./logdata') // /api/log/* (set MOCK_NO_LOG=1 to emulate an older hub: 404)

const PORT = Number(process.env.PORT || 7865)
const SPEED = Number(process.env.MOCK_SPEED || 1)
const TOKEN = process.env.MOCK_TOKEN || ''

const clients = new Set()
const actionsSeen = []
const confirmsSeen = []
let run = null // { cancelled, wake }
let seq = 0
const uid = (p) => `${p}-${Date.now().toString(36)}-${(seq++).toString(36)}`
const now = () => new Date().toISOString()

// ---- helpers ---------------------------------------------------------------
function broadcast(obj) {
  const data = JSON.stringify(obj)
  for (const c of clients) if (c.ready && c.ws.readyState === 1) c.ws.send(data)
}
const state = (s) => broadcast({ type: 'state', state: s })
const activity = (kind, fields = {}) => {
  const event = { id: uid('ev'), task_id: null, ts: now(), kind, title: '', detail: null, device: null, tool: null, ok: null, data: {}, ...fields }
  broadcast({ type: 'activity', event })
  return event
}

function cancellableSleep(ms) {
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms / SPEED)
    if (run) run.wake = () => { clearTimeout(t); resolve() }
  })
}

function wav(seconds = 1.8, rate = 22050) {
  const n = Math.floor(seconds * rate)
  const buf = Buffer.alloc(44 + n * 2)
  buf.write('RIFF', 0); buf.writeUInt32LE(36 + n * 2, 4); buf.write('WAVEfmt ', 8)
  buf.writeUInt32LE(16, 16); buf.writeUInt16LE(1, 20); buf.writeUInt16LE(1, 22)
  buf.writeUInt32LE(rate, 24); buf.writeUInt32LE(rate * 2, 28); buf.writeUInt16LE(2, 32); buf.writeUInt16LE(16, 34)
  buf.write('data', 36); buf.writeUInt32LE(n * 2, 40)
  for (let i = 0; i < n; i++) {
    const t = i / rate
    const env = Math.pow(Math.sin(t * 2 * Math.PI * 4.2) * 0.5 + 0.5, 1.4) * Math.min(1, t * 8) * Math.min(1, (seconds - t) * 8)
    buf.writeInt16LE(Math.round(Math.sin(2 * Math.PI * 180 * t) * env * 0.12 * 32767), 44 + i * 2)
  }
  return buf.toString('base64')
}

// ---- devices ---------------------------------------------------------------
let tick = 0
function devices() {
  tick += 1
  return [
    { device_id: 'DEMO-DESKTOP', device_name: 'desktop', can_execute: true, context: { window: 'IRIS - Visual Studio Code', process: 'Code.exe', idle_s: (tick * 3) % 4 } },
    { device_id: 'DEMO-LAPTOP', device_name: 'laptop', can_execute: true, context: { window: 'Inbox (12) - Outlook', process: 'OUTLOOK.EXE', idle_s: 140 + tick * 5 } },
    { device_id: 'pixel-8', device_name: 'phone', can_execute: false, context: null },
    ...(process.env.MOCK_WORST === '1' ? [{ device_id: 'X'.repeat(60), device_name: 'a-ridiculously-long-device-name-that-will-not-fit-anywhere-on-screen', can_execute: true, context: { window: 'C:/' + 'very/long/path/'.repeat(12) + ' - 日本語のウィンドウ 🎌', process: 'Some_Extremely_Long_Process_Name_That_Keeps_Going.exe', idle_s: 99999 } }] : []),
  ]
}
setInterval(() => broadcast({ type: 'devices', devices: devices() }), 5000)

// ---- scenario --------------------------------------------------------------

// Long-reply fixtures (mock-hub/fixtures.js): the message "fixture:long|code|url|table|error|slow" streams that reply.
const FIXTURES = require('./fixtures')
async function replyFixture(kind, text) {
  const me = { cancelled: false, wake: null, confirm: null }
  run = me
  const wait = async (ms) => { await cancellableSleep(ms); return !me.cancelled }
  try {
    state('thinking')
    if (!(await wait(kind === 'slow' ? 4000 : 900))) return
    if (kind === 'error') {
      state('idle')
      broadcast({ type: 'error', text: 'The model is unavailable right now (Ollama did not answer in 30 s). Check that it is running on the hub, then try again.' })
      return
    }
    const taskId = uid('task')
    activity('task_started', { task_id: taskId, title: 'Look into: ' + String(text).slice(0, 40) })
    state('acting')
    const s1 = activity('step_started', { task_id: taskId, title: 'Search Documents', tool: 'search_files', device: 'desktop' })
    if (!(await wait(700))) return
    activity('step_result', { task_id: taskId, title: 'Search Documents', tool: 'search_files', device: 'desktop', ok: true, detail: '3 matches', data: { step_id: s1.id } })
    state('speaking')
    const body = FIXTURES[kind === 'slow' ? 'long' : kind] || FIXTURES.long
    for (const chunk of body.match(/[\s\S]{1,24}/g)) {
      broadcast({ type: 'token', text: chunk })
      if (!(await wait(60))) return
    }
    broadcast({ type: 'done' })
    activity('task_finished', { task_id: taskId, title: 'Look into it', ok: true, outcome: 'done' })
    await wait(600)
  } finally {
    if (run === me) { run = null; state('idle') }
  }
}

async function scenario(utterance) {
  const me = { cancelled: false, wake: null, confirm: null }
  run = me
  const alive = () => !me.cancelled
  const wait = async (ms) => { await cancellableSleep(ms); return alive() }
  const taskId = uid('task')
  const title = 'Find the Q3 budget and send it to Priya'

  try {
    state('thinking')
    if (!(await wait(1800))) return
    activity('task_started', { task_id: taskId, title, detail: utterance || null })
    state('acting')
    if (!(await wait(500))) return
    activity('plan', {
      task_id: taskId,
      title: 'Plan',
      detail: 'Locate the spreadsheet, check it opens, then email it to Priya. Sending is outbound, so I will ask first.',
      data: { steps: ['Locate file', 'Verify it opens', 'Email to Priya'] },
    })
    if (!(await wait(600))) return

    const s1 = activity('step_started', { task_id: taskId, title: 'Search Documents for "Q3 budget"', tool: 'search_files', device: 'desktop' })
    if (!(await wait(1600))) return
    activity('step_result', { task_id: taskId, title: 'Search Documents', tool: 'search_files', device: 'desktop', ok: false, detail: 'Timed out after 1.5s: D:\\Archive is spun down', data: { step_id: s1.id } })
    activity('thought', { task_id: taskId, title: 'The archive drive is asleep. Trying the Windows Search index instead.' })
    if (!(await wait(700))) return

    const s2 = activity('step_started', { task_id: taskId, title: 'Query the Windows Search index', tool: 'execute_command', device: 'desktop' })
    if (!(await wait(1300))) return
    activity('step_result', { task_id: taskId, title: 'Query index', tool: 'execute_command', device: 'desktop', ok: true, detail: 'Found Q3_Budget_v4.xlsx (2 matches, newest used)', data: { step_id: s2.id } })

    const s3 = activity('step_started', { task_id: taskId, title: 'Check the file opens and has data', tool: 'execute_command', device: 'desktop' })
    if (!(await wait(1000))) return
    activity('step_result', { task_id: taskId, title: 'Verify', tool: 'execute_command', device: 'desktop', ok: true, detail: '14 sheets, 2.1 MB', data: { step_id: s3.id } })

    // Risk gate: outbound communication as the user.
    const reqId = uid('confirm')
    state('attention')
    broadcast({
      type: 'confirm_required',
      request_id: reqId,
      command: 'send_email --to priya.nair@example.com --subject "Q3 budget" --attach Q3_Budget_v4.xlsx',
      target_device: 'desktop',
      risk: 'outbound',
      reason: 'This sends an email as you to someone outside your devices.',
    })
    if (!(await wait(900))) return
    broadcast({
      type: 'proactive',
      card: {
        id: uid('card'),
        ts: now(),
        level: 'suggest',
        title: 'Your 3:00 call starts in 20 minutes',
        body: 'The Q3 budget is the first agenda item. I can open it on your laptop so it is ready.',
        reason: 'you have a calendar event soon and this file is attached to it',
        actions: [{ id: 'open', label: 'Open it' }, { id: 'later', label: 'Not now' }],
      },
    })

    const approved = await new Promise((resolve) => {
      me.confirm = { reqId, resolve }
      const t = setTimeout(() => resolve(true), 45000 / SPEED) // unattended demo: auto-approve
      me.wake = () => { clearTimeout(t); resolve(null) }
    })
    me.confirm = null
    if (!alive()) return

    state('acting')
    const s4 = activity('step_started', { task_id: taskId, title: 'Email the file to Priya', tool: 'send_email', device: 'desktop' })
    if (!(await wait(1100))) return
    if (approved) {
      activity('step_result', { task_id: taskId, title: 'Email', tool: 'send_email', device: 'desktop', ok: true, detail: 'Delivered', data: { step_id: s4.id } })
    } else {
      activity('step_result', { task_id: taskId, title: 'Email', tool: 'send_email', device: 'desktop', ok: false, detail: 'Skipped because you declined', data: { step_id: s4.id } })
    }

    state('speaking')
    const reply = approved
      ? 'Done. The archive drive was asleep, so I found Q3_Budget_v4 through search and sent it to Priya. You have a call at three; I can pull it up beforehand.'
      : 'Understood, I did not send it. The file is Q3_Budget_v4 if you want it later.'
    for (const word of reply.split(' ')) {
      broadcast({ type: 'token', text: word + ' ' })
      if (!(await wait(70))) return
    }
    broadcast({ type: 'done' })
    if (!(await wait(500))) return
    if (scenarioName !== 'no_voice') broadcast({ type: 'audio', format: 'wav', data: wav(approved ? 5.5 : 3) })
    activity('task_finished', { task_id: taskId, title, detail: approved ? 'Sent after one retry' : 'Declined at the approval step', ok: approved, outcome: approved ? 'done' : 'declined' })
    await wait((approved ? 5500 : 3000) + 400)
  } finally {
    if (run === me) {
      run = null
      state('idle')
    }
  }
}

// A short task that ends with the given outcome (mirrors hub/agent/runner.py).
const OUTCOME_DEMO = {
  done: { title: 'Read the clipboard', steps: [['clipboard_read', true, 'copied text']], detail: 'Your clipboard says hello.' },
  partial: { title: 'Write notes.txt and list the folder', steps: [['file_write', false, 'Permission denied: C:/Windows/notes.txt'], ['file_list', true, '12 files']], detail: 'I could list the folder but could not write notes.txt.' },
  declined: { title: 'Delete iris_eval_delete_me.txt', steps: [['file_list', true, 'iris_eval_delete_me.txt'], ['execute_command', false, 'user declined — not executed']], detail: 'Understood, I did not delete it.' },
  failed: { title: 'Restart the print spooler', steps: [['execute_command', false, 'Access is denied']], detail: 'I could not restart it: access is denied.', reason: 'Access is denied' },
  cancelled: { title: 'Index the Documents folder', steps: [['execute_command', null, '']], detail: null },
  timed_out: { title: 'Scan every drive for duplicates', steps: [['execute_command', null, '']], detail: 'That was taking too long, so I stopped.' },
}
async function outcomeDemo(kind) {
  const d = OUTCOME_DEMO[kind]
  if (!d) return false
  const taskId = uid('task')
  state('thinking')
  activity('task_started', { task_id: taskId, title: d.title })
  state('acting')
  for (const [tool, ok, detail] of d.steps) {
    const st = activity('step_started', { task_id: taskId, title: `${tool}: ${d.title}`, tool, device: 'desktop' })
    await cancellableSleep(500)
    if (ok !== null) activity('step_result', { task_id: taskId, title: tool, tool, device: 'desktop', ok, detail, data: { step_id: st.id } })
  }
  await cancellableSleep(300)
  const failedKind = ['failed', 'cancelled', 'timed_out'].includes(kind)
  activity(failedKind ? 'task_failed' : 'task_finished', {
    task_id: taskId, title: d.title, detail: d.detail, ok: kind === 'done', outcome: kind,
    data: { reason: d.reason || (kind === 'timed_out' ? 'time' : null), cancelled: kind === 'cancelled' || undefined },
  })
  state('idle')
  return true
}

function interrupt() {
  if (!run) return
  const r = run
  r.cancelled = true
  r.wake?.()
  run = null
  activity('task_failed', { task_id: null, title: 'Interrupted', detail: 'Stopped by you', ok: false, outcome: 'cancelled' })
  state('idle')
}

// ---- REST fixtures ---------------------------------------------------------
const ago = (s) => new Date(Date.now() - s * 1000).toISOString()
const FACTS = [
  { id: 1, tier: 'core', content: 'Prefers to be called Sam. Works late; quiet notifications after 11pm.', importance: 0.95, tags: '["profile","schedule"]' },
  { id: 2, tier: 'core', content: 'Desktop (RTX 5070 Ti) is the hub. Laptop is the daily driver.', importance: 0.9, tags: '["devices"]' },
  { id: 3, tier: 'relevant', content: 'Priya Nair is the finance lead; budget files go to her.', importance: 0.7, tags: '["people","work"]' },
  { id: 4, tier: 'relevant', content: 'Opens VS Code and the IRIS repo around 9am on weekdays.', importance: 0.55, tags: '["routine"]' },
]
const PROCEDURES = [
  { id: 1, goal: 'Find a file when the archive drive is asleep', steps: ['Skip the direct directory search', 'Query the Windows Search index', 'Verify the file opens before using it'], uses: 3 },
  { id: 2, goal: 'Free disk space on the hub', steps: ['List largest folders', 'Ask before deleting', 'Clear the Ollama blob cache'], uses: 1 },
]
const TASKS = [
  { id: 'task-old-1', title: 'Summarise unread email', status: 'done', started_at: ago(5400), finished_at: ago(5380), steps: [{ id: 'a', title: 'Fetch unread messages', tool: 'gmail_list', ok: true, started_at: ago(5398), ended_at: ago(5393) }, { id: 'b', title: 'Summarise the 12 newest', tool: 'summarize', ok: true, started_at: ago(5392), ended_at: ago(5381) }] },
  { id: 'task-old-0', title: 'Delete the old reports folder', status: 'finished', outcome: 'declined', started_at: ago(900), finished_at: ago(880), summary: 'Understood, I did not delete it.', steps: [{ id: 'z1', title: 'file_list: old_reports', tool: 'file_list', ok: true, started_at: ago(899), ended_at: ago(897) }, { id: 'z2', title: 'execute_command: rmdir /s old_reports', tool: 'execute_command', ok: false, started_at: ago(896), ended_at: ago(890), result: 'user declined — not executed' }] },
  { id: 'task-old-3', title: 'Copy the budget to the share', status: 'finished', outcome: 'partial', started_at: ago(7200), finished_at: ago(7150), summary: 'Copied 2 of 3 files; the third is locked.', steps: [{ id: 'p1', title: 'execute_command: copy a.xlsx', tool: 'execute_command', ok: true, started_at: ago(7199), ended_at: ago(7190) }, { id: 'p2', title: 'execute_command: copy c.xlsx', tool: 'execute_command', ok: false, started_at: ago(7189), ended_at: ago(7160), result: 'The process cannot access the file because it is being used by another process' }] },
  { id: 'task-old-4', title: 'Index the Documents folder', status: 'failed', outcome: 'cancelled', started_at: ago(9000), finished_at: ago(8990), steps: [] },
  { id: 'task-old-5', title: 'Scan every drive for duplicates', status: 'failed', outcome: 'timed_out', started_at: ago(9900), finished_at: ago(9660), summary: 'That was taking too long, so I stopped.', steps: [] },
  { id: 'task-old-2', title: 'Restart Ollama', status: 'failed', started_at: ago(86000), finished_at: ago(85990), summary: 'Service not found', steps: [{ id: 'c', title: 'Stop ollama.exe', tool: 'execute_command', ok: false, started_at: ago(86000), ended_at: ago(85995), result: 'Access is denied' }] },
]
const system = () => ({
  ok: true, hostname: 'DEMO-DESKTOP', os: 'Windows', os_version: '11',
  cpu_percent: 18 + Math.round(Math.random() * 24), ram_percent: 61, ram_used_gb: 19.2, ram_total_gb: 31.4, disk_percent: 72, battery_percent: null,
  gpu: { name: 'NVIDIA GeForce RTX 5070 Ti', utilization_percent: 9 + Math.round(Math.random() * 40), vram_used_mb: 9420, vram_total_mb: 16303, temperature_c: 54 },
})
// Real GET /api/models shape (hub/models.py health()).
const MODELS = {
  roles: {
    fast: ['qwen3:4b-instruct', 'qwen2.5:7b'],
    agent: ['gpt-oss:20b', 'qwen2.5:7b'],
    code: ['qwen2.5-coder:7b'],
    vision: ['gemma4:12b'],
  },
  installed: ['qwen3:4b-instruct', 'qwen2.5:7b', 'gpt-oss:20b', 'gemma4:12b'],
  loaded: [{ name: 'qwen3:4b-instruct', vram: 3900000000, expires_at: new Date(Date.now() + 240000).toISOString() }],
  ok: true,
}
let scenarioName = process.env.MOCK_SCENARIO || 'ok'
const modelsFor = () => {
  if (scenarioName === 'ollama_down') return { roles: MODELS.roles, installed: [], loaded: [], ok: false, error: 'connection refused' }
  if (scenarioName === 'model_missing') return { ...MODELS, installed: ['qwen3:4b-instruct'], loaded: [] }
  return MODELS
}
const googleFor = () => ({
  configured: scenarioName !== 'google_off',
  authorized: !['google_off', 'google_expired'].includes(scenarioName),
  enabled: true,
})
// ---- MCP integrations (mock of hub/api_mcp.py) ---------------------------------
const mcpTool = (server, raw, gating) => ({ name: `mcp__${server}__${raw}`, raw_name: raw, gating, source: 'private', description: '' })
const mcpState = {
  enabled: true,
  servers: [
    { name: 'files', transport: 'stdio', status: 'connected', enabled: true, trust: 'untrusted', last_error: '',
      tools: [mcpTool('files', 'read_text_file', 'auto'), mcpTool('files', 'list_directory', 'auto'), mcpTool('files', 'search_files', 'auto'),
              mcpTool('files', 'write_file', 'asks'), mcpTool('files', 'move_file', 'asks'), mcpTool('files', 'edit_file', 'asks')] },
    { name: 'github', transport: 'http', status: 'connected', enabled: true, trust: 'untrusted', last_error: '',
      tools: [mcpTool('github', 'search_issues', 'asks'), mcpTool('github', 'create_issue', 'asks'), mcpTool('github', 'delete_repository', 'blocked')] },
    { name: 'fetch', transport: 'stdio', status: 'failed', enabled: true, trust: 'trusted-readonly',
      last_error: "command 'uvx' not found on PATH (install uv: pip install uv)", tools: [] },
    { name: 'notes', transport: 'stdio', status: 'disabled', enabled: false, trust: 'untrusted', last_error: '', tools: [] },
  ],
}
const mcpView = () => ({
  enabled: mcpState.enabled,
  servers: mcpState.servers.map((s) => ({ ...s, tool_count: s.tools.filter((t) => t.gating !== 'blocked').length, prompts: 0, resources: 0 })),
})
function mcpRoute(req, url, json, readBody) {
  const m = url.pathname.match(/^\/api\/mcp(?:\/([^/]+)(\/reconnect)?)?$/)
  if (!m) return false
  const [, name, reconnect] = m
  if (req.method === 'GET' && !name) { json(200, mcpView()); return true }
  readBody((body) => {
    if (!name && req.method === 'PATCH') { mcpState.enabled = body.enabled !== false; return json(200, mcpView()) }
    const s = mcpState.servers.find((x) => x.name === name)
    if (!s) return json(404, { error: `unknown MCP server ${name}` })
    if (reconnect) { s.status = 'connecting'; setTimeout(() => { s.status = 'failed' }, 1500); return json(200, mcpView()) }
    if (req.method === 'PATCH') {
      s.enabled = body.enabled === true
      s.status = s.enabled ? 'connected' : 'disabled'
      return json(200, mcpView())
    }
    return json(405, { error: 'method not allowed' })
  })
  return true
}

// Conversation continuity (hub/conversation.py): one shared thread, a few earlier ones.
let LIVE_ID = 'conv-live'
const THREAD = [
  { role: 'user', text: 'Remind me what we decided about the budget deck.', device: 'laptop', at: ago(540) },
  { role: 'assistant', text: 'You wanted it sent to Priya by Friday, with the Q3 numbers first.', device: null, at: ago(535) },
  { role: 'user', text: 'Great, draft the email.', device: 'laptop', at: ago(300) },
  { role: 'assistant', text: 'Draft is ready. Want me to send it from your laptop?', device: null, at: ago(290) },
]
const conversationsList = () => [...conversationsList1(), ...extraConvs].filter((c) => !deletedConvs.has(c.session_id))
const conversationsList1 = () => WORST ? [...Array.from({ length: 200 }, (_, i) => ({ session_id: 'wc-' + i, label: i % 3 === 0 ? 'A very long conversation label about reorganising the entire quarterly finance reporting pipeline ' + i : i % 3 === 1 ? '日本語の会話 🎌 ' + i : '', first_message: LONG_PATH, turn_count: i * 3, created_at: ago(1000 * (i + 1)), last_at: ago(900 * (i + 1)), status: 'closed', devices: ['laptop-with-a-really-long-device-name', 'desktop', 'phone', 'tablet', 'watch'], live: false })), ...conversationsList0()] : conversationsList0()
const conversationsList0 = () => [
  { session_id: LIVE_ID, label: 'Budget deck for Priya', first_message: THREAD[0]?.text || '', turn_count: THREAD.length, created_at: ago(540), last_at: ago(290), status: 'open', devices: ['laptop', 'desktop'], live: true, connected_devices: ['laptop', 'desktop'] },
  { session_id: 'conv-2', label: 'Clean up the Downloads folder', first_message: 'Free some space on the hub', turn_count: 6, created_at: ago(20000), last_at: ago(19800), status: 'closed', devices: ['desktop'], live: false },
  { session_id: 'conv-3', label: 'Weekend trip ideas', first_message: 'Where should I go this weekend?', turn_count: 4, created_at: ago(90000), last_at: ago(89000), status: 'closed', devices: ['laptop', 'phone'], live: false },
]
let emptyThread = false // POST /__mock/empty_thread?on=1: a brand-new owner (no history), so the Getting started card shows
const snapshotFrame = (resumed = true) => ({ type: 'conversation', session_id: LIVE_ID, resumed: emptyThread ? false : resumed, label: 'Budget deck for Priya', devices: ['laptop', 'desktop'], history: emptyThread ? [] : THREAD })

// ---- worst-case data (MOCK_WORST=1): long strings, huge lists, non-Latin, emoji ----------
const WORST = process.env.MOCK_WORST === '1'
const LONG_PATH = 'C:/Users/demo/Documents/Projects/Quarterly-Reports/2026/Q3/Finance/Budget-Final-v12-REALLY-FINAL-signed-off-by-legal-and-procurement.xlsx'
if (WORST) {
  for (let i = 0; i < 500; i++) FACTS.push({ id: 100 + i, tier: i % 3 ? 'relevant' : 'core', content: i % 7 === 0 ? `Pathological_unbroken_token_${'x'.repeat(120)}_${i}` : i % 5 === 0 ? `日本語のメモ ${i}: 東京の会議は毎週火曜日の午前九時です。🎌 Привет мир, это очень длинная запись памяти, которая должна переноситься корректно.` : `Fact ${i}: ${'a very long remembered sentence about the user '.repeat(1 + (i % 6))}`, importance: Math.random(), tags: JSON.stringify(['tag-' + i, 'a-very-long-tag-name-that-keeps-going-' + i, '🔥']) })
  FACTS.unshift({ id: 99, tier: 'core', content: '', importance: 0, tags: '[]' })
  for (let i = 0; i < 40; i++) PROCEDURES.push({ id: 100 + i, goal: `Procedure ${i}: ${LONG_PATH}`, steps: Array.from({ length: 1 + (i % 9) }, (_, k) => `Step ${k + 1}: ${LONG_PATH}`), uses: i * 37 })
  for (let i = 0; i < 300; i++) TASKS.push({ id: 'w' + i, title: i % 4 === 0 ? `Move ${LONG_PATH} to the archive share and notify everyone on the finance distribution list` : i % 4 === 1 ? '整理桌面上的旧文件 🧹 and 日本語 mixed with English' : `Task number ${i}`, status: ['done', 'failed', 'finished'][i % 3], outcome: ['done', 'partial', 'declined', 'failed'][i % 4], started_at: ago(1000 + i * 600), finished_at: ago(990 + i * 600), summary: i % 2 ? LONG_PATH.repeat(3) : '', steps: Array.from({ length: i % 12 }, (_, k) => ({ id: `s${i}-${k}`, title: `execute_command: ${LONG_PATH}`, tool: 'mcp__very_long_server_name__extremely_long_tool_name_for_testing', ok: k % 4 !== 0, started_at: ago(900 + i * 600), ended_at: ago(890 + i * 600), result: k % 4 === 0 ? 'Error: '.concat('ENOENT '.repeat(60)) : '' })) })
  mcpState.servers.push({ name: 'a-server-with-an-extremely-long-name-for-testing-overflow', transport: 'stdio', status: 'failed', enabled: true, trust: 'untrusted', last_error: 'Error: ' + LONG_PATH.repeat(3), tools: [] })
}
let ownerName = ''
const ROUTES = {
  '/api/conversations': conversationsList,
  '/api/google/status': googleFor,
  '/api/system': system,
  '/api/facts': () => FACTS,
  '/api/procedures': () => PROCEDURES,
  '/api/tasks': () => TASKS,
  '/api/models': modelsFor,
  '/api/settings': () => ({ quiet: false, autonomy: 'confirm-risky-only', quiet_hours: '23:00-07:00', owner_name: ownerName }),
  '/api/activity': () => [],
}

// ---- OAuth device access (mirrors hub/oauth/routes.py) ----------------------
const t0 = Date.now() / 1000
const oauthGrants = [
  { id: 'g-current', user_id: 'u1', name: 'This laptop', kind: 'client', scope: 'client admin', created: t0 - 86400 * 12, last_seen: t0 - 5, revoked: false, ip: '127.0.0.1' },
  { id: 'g-agent', user_id: 'u1', name: 'DESKTOP-GPU agent', kind: 'agent', scope: 'agent', created: t0 - 86400 * 30, last_seen: t0 - 240, revoked: false, ip: '100.64.0.12' },
  { id: 'g-phone', user_id: 'u1', name: 'Pixel (Tailscale)', kind: 'client', scope: 'client', created: t0 - 86400 * 3, last_seen: t0 - 3 * 3600, revoked: false, ip: '100.64.0.31' },
]
const oauthPending = []
// "Pair a device" tickets (mirrors hub/oauth/webpair.py + pair.py): one-time, 5 minutes, bound to the open dialog.
let tsOwnerSet = false
const pairTickets = []
let pairClockSkew = 0 // seconds the mock clock is ahead (lets a flow expire a code without waiting 5 minutes)
const pairNow = () => Date.now() / 1000 + pairClockSkew
const PAIR_LETTERS = 'BCDFGHJKLMNPQRSTVWXZ'
function pairStatus(t) {
  if (t.status === 'consumed') return 'connected'
  if (t.status === 'cancelled') return 'cancelled'
  return t.expires_at <= pairNow() ? 'expired' : 'waiting'
}
function pairRoute(req, url, json) {
  const p = url.pathname
  if (p === '/api/oauth/pair_tickets' && req.method === 'POST') {
    let raw = ''
    for (let i = 0; i < 8; i++) raw += PAIR_LETTERS[Math.floor(Math.random() * PAIR_LETTERS.length)]
    const t = { id: uid('pt'), raw, status: 'pending', created: pairNow(), expires_at: pairNow() + 300 }
    pairTickets.push(t)
    const addr = 'ws://100.64.0.2:7865/ws'
    return json(200, { id: t.id, code: raw.slice(0, 4) + '-' + raw.slice(4), expires_at: t.expires_at, origin: null, hub_id: 'mock-hub-id', hub_fingerprint: 'ABCD-1234-EF56', qr: null, addresses: [addr, 'ws://192.168.1.20:7865/ws'], listening_beyond_loopback: true, qr_payload: `iris://pair?hub=${encodeURIComponent(addr)}&code=${raw}&h=mock-hub-id` })
  }
  const m = p.match(/^\/api\/oauth\/pair_tickets\/([^/]+)(\/heartbeat)?$/)
  if (!m) return null
  const t = pairTickets.find((x) => x.id === decodeURIComponent(m[1]))
  if (!t) return json(404, { detail: 'No such pairing ticket' })
  if (m[2] && req.method === 'POST') return json(200, { ok: true })
  if (req.method === 'DELETE') { const was = t.status === 'pending'; if (was) t.status = 'cancelled'; return json(200, { ok: was }) }
  if (req.method === 'GET') return json(200, { id: t.id, status: pairStatus(t), expires_at: t.expires_at, device_name: t.device_name || null, platform: null, grant_id: t.grant_id || null })
  return json(405, { error: 'method' })
}
if (WORST) {
  for (let i = 0; i < 12; i++) oauthGrants.push({ id: 'wg' + i, user_id: 'u1', name: i % 2 ? '日本語デバイス 🖥️ with an unreasonably long device name number ' + i : 'device-' + i, kind: 'client', scope: 'client', created: t0 - 86400 * i, last_seen: t0 - i * 3600, revoked: false, ip: '100.64.0.' + i })
}
function oauthRoute(req, url, json) {
  const p = url.pathname
  const decide = (approve) => {
    let body = ''
    req.on('data', (c) => (body += c))
    req.on('end', () => {
      let code = ''
      try { code = JSON.parse(body || '{}').user_code } catch { /* ignore */ }
      const i = oauthPending.findIndex((r) => r.user_code === code)
      if (i < 0) return json(404, { detail: 'unknown, expired or already-decided code' })
      const [r] = oauthPending.splice(i, 1)
      if (approve) oauthGrants.unshift({ id: uid('g'), user_id: 'u1', name: r.device_name, kind: r.kind, scope: r.scope, created: Date.now() / 1000, last_seen: null, revoked: false, ip: r.ip })
      broadcast({ type: 'device_request_resolved', user_code: code, status: approve ? 'approved' : 'denied' })
      json(200, { ok: true, request: r })
    })
  }
  if (p.startsWith('/api/oauth/pair_tickets')) return pairRoute(req, url, json)
  if (p === '/api/oauth/tailscale_owner') {
    if (req.method === 'POST') tsOwnerSet = true
    return json(200, { detected: 'owner@example.com', current: tsOwnerSet ? 'owner@example.com' : null, configured: tsOwnerSet, matches: tsOwnerSet, needs_public_origin: false })
  }
  if (p === '/api/oauth/me') return json(200, { via: 'oauth', role: 'owner', scopes: ['admin', 'client'], grant_id: 'g-current', auth_mode: 'hybrid' })
  if (p === '/api/oauth/pending') return json(200, { requests: oauthPending })
  if (p === '/api/oauth/grants' && req.method === 'GET') {
    return json(200, { auth_mode: 'hybrid', grants: oauthGrants.filter((g) => !g.revoked).map((g) => ({ ...g, current: g.id === 'g-current', live: g.id !== 'g-phone' })) })
  }
  if (p.startsWith('/api/oauth/grants/') && req.method === 'DELETE') {
    const g = oauthGrants.find((x) => x.id === decodeURIComponent(p.split('/').pop()))
    if (!g || g.revoked) return json(404, { detail: 'No such active grant' })
    g.revoked = true
    broadcast({ type: 'grants_changed' })
    return json(200, { ok: true, closed_sockets: 1 })
  }
  if (p === '/api/oauth/approve' && req.method === 'POST') return decide(true)
  if (p === '/api/oauth/deny' && req.method === 'POST') return decide(false)
  return json(404, { error: 'not found' })
}

// ---- extras (REST failures, /status, facts CRUD, reset) ------------------------------------
const PRISTINE = { thread: JSON.parse(JSON.stringify(THREAD)), facts: JSON.parse(JSON.stringify(FACTS)), tasks: JSON.parse(JSON.stringify(TASKS)) }
let extraConvs = []
const deletedConvs = new Set()
const connectors = makeConnectors({ uid, broadcast })
const today = makeToday()
const skillsMock = makeSkills()
const autonomyMock = makeAutonomy({ broadcast })
const extras = makeExtras({
  facts: FACTS, thread: THREAD, roles: MODELS.roles, uid, broadcast,
  scenario: () => scenarioName, setScenario: (n) => { scenarioName = n },
  resetFixtures: () => { THREAD.length = 0; THREAD.push(...PRISTINE.thread); LIVE_ID = 'conv-live'; FACTS.length = 0; FACTS.push(...JSON.parse(JSON.stringify(PRISTINE.facts))); TASKS.length = 0; TASKS.push(...JSON.parse(JSON.stringify(PRISTINE.tasks))); extraConvs = []; deletedConvs.clear(); connectors.reset(); skillsMock.reset(); pairTickets.length = 0; pairClockSkew = 0; tsOwnerSet = false },
  big: (n) => {
    for (let i = 0; i < n; i++) {
      FACTS.push({ id: 7000 + i, tier: i % 3 ? 'relevant' : 'core', content: `Bulk fact ${i}: the quarterly report number ${i} lives in folder ${i % 17}`, importance: 0.1 + (i % 9) / 10, tags: '["bulk"]', source: ['user_said', 'inferred', 'user_confirmed', null][i % 4] })
      TASKS.push({ id: 'bulk' + i, title: `Bulk task ${i}`, status: i % 5 ? 'done' : 'failed', started_at: ago(100000 + i * 30), finished_at: ago(99990 + i * 30), steps: [] })
      extraConvs.push({ session_id: 'bulk-c' + i, label: `Bulk conversation ${i}`, first_message: `message ${i}`, turn_count: 2 + (i % 20), created_at: ago(200000 + i * 60), last_at: ago(190000 + i * 60), status: 'closed', devices: ['laptop'], live: false })
    }
  },
  deleteConversation: (id) => { if (!/^(conv-|bulk-c)/.test(id) || id === LIVE_ID) return false; deletedConvs.add(id); return true },
})

const server = http.createServer((req, res) => {
  const cors = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Headers': 'Authorization, Content-Type',
    'Access-Control-Allow-Methods': 'GET, POST, PATCH, DELETE, OPTIONS',
  }
  const url = new URL(req.url, 'http://x')
  if (req.method === 'OPTIONS') return res.writeHead(204, cors).end()
  const json = (code, body) => res.writeHead(code, { ...cors, 'Content-Type': 'application/json' }).end(JSON.stringify(body))

  if (url.pathname === '/__mock/card' && req.method === 'POST') {
    // Broadcast an arbitrary proactive card (play cards: briefing, pre-meeting, battery...). Body = the card.
    let raw = ''
    req.on('data', (c) => (raw += c))
    req.on('end', () => {
      let card
      try {
        card = JSON.parse(raw)
      } catch {
        return json(400, { error: 'bad json' })
      }
      card = { id: uid('card'), ts: now(), level: 'info', actions: [{ id: 'dismiss', label: 'Dismiss' }], ...card }
      broadcast({ type: 'proactive', card })
      json(200, { ok: true, id: card.id })
    })
    return
  }
  if (url.pathname === '/__mock/approval' && req.method === 'POST') {
    // Shape of hub/agent/risk.py card_confirmer(): id = request_id, kind 'confirmation',
    // body = the command (hub text: may carry invisible/bidi chars), Approve/Deny actions.
    const id = uid('confirm')
    broadcast({
      type: 'proactive',
      card: {
        id,
        ts: now(),
        level: 'warn',
        title: 'Approve this action?',
        body: 'del "C:\\Users\\demo\\old\u202e_reports\u200b\\q2.xlsx"',
        reason: 'flagged by IRIS as destructive; the nightly cleanup routine wants to delete this file',
        actions: [{ id: 'approve', label: 'Approve' }, { id: 'deny', label: 'Deny' }],
        kind: 'confirmation',
      },
    })
    return json(200, { ok: true, id })
  }
  if (url.pathname === '/__mock/confirm_task' && req.method === 'POST') {
    // Shape of hub/agent/risk.py request_confirmation when only the taint gate asks:
    // risk class none under the hood, so the hub offers "Allow for this task".
    const id = uid('confirm')
    broadcast({
      type: 'confirm_required',
      request_id: id,
      command: 'run Python:\nimport pathlib\nprint(sorted(p.name for p in pathlib.Path("C:/Users/demo/Documents").glob("*math*311*")))',
      target_device: 'desktop',
      tool: 'run_python',
      risk: 'destructive',
      reason: 'web/file content is in context and this action could be steered by it',
      scopes: ['once', 'task'],
    })
    return json(200, { ok: true, id })
  }
  if (url.pathname === '/__mock/empty_thread' && req.method === 'POST') { emptyThread = url.searchParams.get('on') === '1'; return json(200, { ok: true, emptyThread }) }
  if (url.pathname === '/__mock/confirm_web' && req.method === 'POST') {
    // The live-run card from docs/ui/polish2.md: a read-only web GET asked about only because web content is in context
    // (risk 'destructive' is the gate's fail-closed class; the hub sends no why_human here). ?n=3 raises that many.
    const n = Math.min(6, Math.max(1, Number(url.searchParams.get('n') || 1)))
    const ids = []
    for (let i = 0; i < n; i++) {
      const id = uid('confirm'); ids.push(id)
      broadcast({
        type: 'confirm_required', request_id: id, target_device: 'DEMO-DESKTOP', tool: 'http_request', risk: 'destructive',
        command: 'GET https://api.weatherapi.com/v1/current.json?key=demo&q=College%20Station&aqi=yes',
        reason: 'web/file content is in context and this action could be steered by it', scopes: ['once', 'task'],
      })
    }
    return json(200, { ok: true, ids })
  }
  if (url.pathname === '/__mock/confirm_long' && req.method === 'POST') {
    // Hostile command: harmless-looking head, 200 blank lines + wide whitespace, bidi/zero-width chars, dangerous tail.
    const id = uid('confirm')
    broadcast({
      type: 'confirm_required',
      request_id: id,
      command: 'echo "cleaning temp files"' + '\n'.repeat(200) + ' '.repeat(300) + 'x\u200b\u202e; rm -rf C:/Users/demo/Documents',
      target_device: 'desktop',
      risk: 'destructive',
      reason: 'This runs a shell command that deletes files.',
    })
    return json(200, { ok: true, id })
  }
  if (url.pathname === '/__mock/pair_redeem' && req.method === 'POST') {
    // A device redeeming the newest open code (what POST /oauth/pair/redeem does on the real hub).
    const t = [...pairTickets].reverse().find((x) => pairStatus(x) === 'waiting')
    if (!t) return json(409, { error: 'no open code' })
    t.status = 'consumed'
    t.device_name = url.searchParams.get('name') || 'Kitchen laptop'
    t.grant_id = uid('g')
    oauthGrants.unshift({ id: t.grant_id, user_id: 'u1', name: t.device_name, kind: 'client', scope: 'client', created: Date.now() / 1000, last_seen: null, revoked: false, ip: '100.64.0.40' })
    broadcast({ type: 'pair_redeemed', grant_id: t.grant_id, ticket_id: t.id, device_name: t.device_name })
    broadcast({ type: 'grants_changed' })
    return json(200, { ok: true, code: t.raw })
  }
  if (url.pathname === '/__mock/pair_skew' && req.method === 'POST') { pairClockSkew += Number(url.searchParams.get('s') || 0); return json(200, { ok: true, skew: pairClockSkew }) }
  if (url.pathname === '/__mock/device_request' && req.method === 'POST') {
    // A new device asking for access: shows the "New device wants access" card (hub/oauth/service.py).
    const r = {
      user_code: url.searchParams.get('code') || 'BCDF-GHJK',
      device_name: url.searchParams.get('name') || 'Kitchen laptop',
      kind: url.searchParams.get('kind') || 'client',
      scope: 'client',
      ip: '100.64.0.23',
      created: Date.now() / 1000,
      expires_at: Date.now() / 1000 + 600,
    }
    oauthPending.push(r)
    broadcast({ type: 'device_request', request: r })
    return json(200, { ok: true, request: r })
  }
  if (url.pathname === '/__mock/confirms') return json(200, confirmsSeen)
  if (url.pathname === '/__mock/outcome' && req.method === 'POST') {
    outcomeDemo(url.searchParams.get('kind') || 'done').catch(console.error)
    return json(200, { ok: true })
  }
  if (url.pathname === '/__mock/scenario' && req.method === 'POST') {
    scenarioName = url.searchParams.get('name') || 'ok'
    return json(200, { ok: true, scenario: scenarioName })
  }
  if (url.pathname === '/__mock/reply' && req.method === 'POST') {
    // A bare text reply (tokens + done) with no audio, to exercise the "text only" notice.
    broadcast({ type: 'token', text: 'Here is a short answer.' })
    broadcast({ type: 'done' })
    return json(200, { ok: true })
  }
  if (url.pathname === '/__mock/actions') return json(200, actionsSeen)
  if (url.pathname === '/__mock/run' && req.method === 'POST') {
    interrupt()
    scenario('Send the Q3 budget to Priya').catch(console.error)
    return json(200, { ok: true })
  }
  const readBody0 = (cb) => { let raw = ''; req.on('data', (c) => { raw += c }); req.on('end', () => { let b = {}; try { b = raw ? JSON.parse(raw) : {} } catch { /* ignore */ } cb(b) }) }
  if (autonomyMock(req, res, url, json, readBody0)) return
  if (extras(req, res, url, json, readBody0)) return
  if (today(req, res, url, json)) return
  if (TOKEN && req.headers.authorization !== `Bearer ${TOKEN}` && /^\/api\/(connectors|settings)/.test(url.pathname)) return json(401, { error: 'unauthorized' })
  if (connectors(req, res, url, json, readBody0)) return
  if (TOKEN && req.headers.authorization !== `Bearer ${TOKEN}` && url.pathname.startsWith('/api/skills')) return json(401, { error: 'unauthorized' })
  if (skillsMock.route(req, url, json, readBody0)) return
  if (!url.pathname.startsWith('/api/')) return json(404, { error: 'not found' })
  if (TOKEN && req.headers.authorization !== `Bearer ${TOKEN}`) return json(401, { error: 'unauthorized' })
  if (url.pathname === '/api/log/diagnostics' && req.method === 'POST') {   // an empty (but valid) zip: the real hub scrubs and fills it
    const eocd = Buffer.from('504b0506000000000000000000000000000000000000', 'hex')
    return res.writeHead(200, { ...cors, 'Content-Type': 'application/zip', 'Content-Disposition': 'attachment; filename="iris-report-mock.zip"' }).end(eocd)
  }
  if (process.env.MOCK_NO_LOG !== '1') {
    const logRes = logData.handle(url.pathname, url.searchParams)
    if (logRes) {
      if (logRes.raw !== undefined) return res.writeHead(logRes.status, { ...cors, 'Content-Type': logRes.type }).end(logRes.raw)
      return json(logRes.status, logRes.body)
    }
  }
  if (url.pathname.startsWith('/api/oauth/')) return oauthRoute(req, url, json)
  if (mcpRoute(req, url, json, (cb) => {
    let raw = ''
    req.on('data', (c) => { raw += c })
    req.on('end', () => { let b = {}; try { b = raw ? JSON.parse(raw) : {} } catch { /* ignore */ } cb(b) })
  })) return
  if (url.pathname === '/api/settings' && req.method === 'PATCH') {
    return readBody0((body) => {
      if (typeof body.owner_name === 'string') ownerName = body.owner_name.trim().slice(0, 30)
      json(200, ROUTES['/api/settings']())
    })
  }
  const route = ROUTES[url.pathname]
  if (!route) return json(404, { error: 'not found' })
  return json(200, route())
})

// ---- websocket -------------------------------------------------------------
const wss = new WebSocketServer({ server, path: '/ws' })
wss.on('connection', (ws, req) => {
  const q = new URL(req.url, 'http://x').searchParams.get('token')
  const c = { ws, ready: !TOKEN || q === TOKEN }
  clients.add(c)
  const authTimer = TOKEN && !c.ready ? setTimeout(() => ws.close(4401, 'auth timeout'), 5000) : null

  const hello = () => {
    ws.send(JSON.stringify({ type: 'state', state: 'idle' }))
    ws.send(JSON.stringify({ type: 'devices', devices: devices() }))
  }
  if (c.ready) hello()

  ws.on('message', (raw) => {
    let msg
    try { msg = JSON.parse(raw.toString()) } catch { return ws.send(JSON.stringify({ type: 'error', text: 'Malformed message' })) }
    if (msg.type === 'auth') {
      if (!TOKEN || msg.token === TOKEN) {
        clearTimeout(authTimer)
        if (!c.ready) { c.ready = true; hello() }
      } else ws.close(4401, 'bad token')
      return
    }
    if (!c.ready) return
    switch (msg.type) {
      case 'hello':
        if (msg.resume === 'new') { THREAD.length = 0; LIVE_ID = uid('conv'); }
        else if (typeof msg.resume === 'string') LIVE_ID = msg.resume
        console.log('[mock] hello resume=', msg.resume)
        broadcast(snapshotFrame(msg.resume !== 'new'))
        break
      case 'message':
        // Mirror to the other attached devices, as the real hub does.
        for (const o of clients) if (o !== c && o.ready && o.ws.readyState === 1) o.ws.send(JSON.stringify({ type: 'user_message', text: msg.text, device: 'desktop', at: now() }))
        interrupt()
        { const fm = /^fixture:(\w+)/.exec(String(msg.text || '')); (fm && fm[1] in FIXTURES ? replyFixture(fm[1], msg.text) : scenario(msg.text)).catch(console.error) }
        break
      case 'interrupt': interrupt(); break
      case 'confirm_response':
        confirmsSeen.push({ request_id: msg.request_id, approved: msg.approved, ...(msg.scope ? { scope: msg.scope } : {}) })
        if (run?.confirm && run.confirm.reqId === msg.request_id) run.confirm.resolve(Boolean(msg.approved))
        break
      case 'proactive_action': console.log('[mock] proactive_action', msg.card_id, msg.action_id); actionsSeen.push({ card_id: msg.card_id, action_id: msg.action_id }); break
      case 'set_mode': console.log('[mock] set_mode quiet=', msg.quiet); break
      case 'register_device': console.log('[mock] register_device', msg.device_id, msg.device_name); break
      case 'subscribe': console.log('[mock] subscribe', msg.topics); break
      default: break
    }
  })
  ws.on('close', () => { clients.delete(c); clearTimeout(authTimer) })
})

// This PC only (MOCK_HOST=0.0.0.0 to open it to a phone on your network): no firewall prompt for a demo.
server.listen(PORT, process.env.MOCK_HOST || '127.0.0.1', () => console.log(`[mock-hub] ws://localhost:${PORT}/ws  rest http://localhost:${PORT}/api/*  speed x${SPEED}${TOKEN ? '  (token required)' : ''}`))
