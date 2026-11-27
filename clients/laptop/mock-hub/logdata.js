// Mock of the hub's /api/log/* (hub/api_logs.py) with a realistic scenario:
// a task with a failed step, a retry + model fallback, a declined confirmation,
// a permission prompt that was approved, and a plain chat. Shapes match
// hub/logview.py exactly.
const base = Date.now() - 4 * 3600 * 1000
const at = (sec) => new Date(base + sec * 1000).toISOString()

const S1 = '3f1c9b52-6d3e-4a0e-9a64-0c2f8d7b1a11'
const S2 = '8a7e2d10-51b4-4c3f-b2f0-7d9e4c6a2b22'
const S3 = 'c4d1e8f3-0a92-4be7-8f15-2b6a9d3c4e33'

let n = 0
const item = (type, ts, extra) => ({ seq: ++n, type, ts: at(ts), ...extra })
const ev = (tag, ts, level, title, extra = {}) =>
  item('event', ts, { kind: tag, tag, level, title, detail: null, task_id: 'task-a', ok: null, outcome: null, data: {}, ...extra })

const t1Items = [
  item('user', 0, { turn_id: 1, text: 'Clean up old.txt on my desktop and tell me what else is in there.', interrupted: false }),
  ev('task_started', 1, 'info', 'Clean up old.txt on my desktop and tell me what else is in there.', { kind: 'task_started', data: { source: 'user' } }),
  ev('plan', 2, 'info', 'Plan', { kind: 'plan', detail: '1. List the Desktop folder\n2. Delete old.txt\n3. Report what is left' }),
  item('tool', 3, {
    tool: 'execute_command', task_id: 'task-a', title: 'Run: dir C:\\Users\\demo\\Desktop', args: { command: 'dir C:\\Users\\demo\\Desktop' },
    ok: false, declined: false, duration_s: 30.0, summary: 'tool timed out after 30s', device: 'DEMO-DESKTOP',
    result: '{"ok": false, "error": "tool timed out after 30s"}', result_chars: 52, result_truncated: false, turn_id: 2, ended_at: at(33),
  }),
  ev('retry', 34, 'warn', 'Retrying after a model error with a simpler request', { kind: 'thought' }),
  ev('fallback', 36, 'warn', 'Continuing on qwen2.5:7b (gpt-oss:20b failed)', { kind: 'thought' }),
  item('tool', 37, {
    tool: 'file_list', task_id: 'task-a', title: 'List C:\\Users\\demo\\Desktop', args: { path: 'C:\\Users\\demo\\Desktop' },
    ok: true, declined: false, duration_s: 0.4, summary: '12 entries', device: 'DEMO-DESKTOP',
    result: '{"ok": true, "entries": ["old.txt", "budget-q3.xlsx", "notes.md", "screenshot-0412.png", "Resume (final).docx"]}',
    result_chars: 5400, result_truncated: true, turn_id: 4, ended_at: at(38),
  }),
  item('event', 40, {
    kind: 'confirmation_requested', tag: 'permission', level: 'warn', task_id: 'task-a', ok: null, outcome: null, data: {},
    title: 'asked to run file_delete - reason: destructive - denied after 8.1 s',
    detail: 'del "C:\\Users\\demo\\Desktop\\old.txt"', confirm_id: 'c-1', tool: 'file_delete', risk: 'destructive',
    reasons: ['destructive'], decision: 'denied', scope: null, latency_s: 8.1,
  }),
  item('tool', 41, {
    tool: 'file_delete', task_id: 'task-a', title: 'Delete old.txt', args: { path: 'C:\\Users\\demo\\Desktop\\old.txt' },
    ok: false, declined: true, duration_s: 8.1, summary: 'user declined - not executed', device: 'DEMO-DESKTOP',
    result: '{"ok": false, "error": "user declined - not executed"}', result_chars: 55, result_truncated: false, turn_id: 6, ended_at: at(49),
  }),
  ev('task_finished', 50, 'warn', 'You declined', {
    kind: 'task_finished', outcome: 'declined', ok: false, detail: 'I left old.txt alone.',
    data: { steps: 3, duration_s: 49.1, model: 'qwen2.5:7b', fell_back_from: 'gpt-oss:20b', source: 'user' },
  }),
  item('assistant', 51, {
    turn_id: 7, interrupted: false, meta: { triage: 'task', served_by: 'qwen2.5:7b', turn: 1 },
    text: 'I listed your Desktop (12 items, including budget-q3.xlsx and notes.md), but you declined the delete, so old.txt is still there.',
  }),
  item('user', 70, { turn_id: 8, text: 'Fine. Open the budget spreadsheet instead.', interrupted: false }),
  ev('task_started', 71, 'info', 'Open the budget spreadsheet', { kind: 'task_started', task_id: 'task-b', data: { source: 'user' } }),
  item('event', 72, {
    kind: 'confirmation_requested', tag: 'permission', level: 'info', task_id: 'task-b', ok: null, outcome: null, data: {},
    title: 'asked to run app_open - reason: taint:web - approved after 3.2 s', detail: 'start "" "C:\\Users\\demo\\Desktop\\budget-q3.xlsx"',
    confirm_id: 'c-2', tool: 'app_open', risk: 'low', reasons: ['taint:web'], decision: 'approved', scope: null, latency_s: 3.2,
  }),
  item('tool', 76, {
    tool: 'app_open', task_id: 'task-b', title: 'Open budget-q3.xlsx', args: { path: 'C:\\Users\\demo\\Desktop\\budget-q3.xlsx' },
    ok: true, declined: false, duration_s: 1.2, summary: 'opened', device: 'DEMO-DESKTOP',
    result: '{"ok": true}', result_chars: 12, result_truncated: false, turn_id: 10, ended_at: at(77),
  }),
  ev('task_finished', 78, 'info', 'Done', { kind: 'task_finished', task_id: 'task-b', outcome: 'done', ok: true, data: { steps: 1, duration_s: 7, model: 'qwen2.5:7b', source: 'user' } }),
  item('assistant', 79, { turn_id: 11, interrupted: false, meta: { triage: 'task', served_by: 'qwen2.5:7b', turn: 2 }, text: 'Opened budget-q3.xlsx.' }),
]

const t2Items = [
  item('user', 3600, { turn_id: 20, text: 'hey, how are you?', interrupted: false }),
  item('assistant', 3601, { turn_id: 21, interrupted: false, meta: { triage: 'reply', served_by: 'qwen3:4b-instruct', turn: 1 }, text: 'Doing well, thanks. What can I do for you?' }),
]

const t3Items = [
  item('user', 7200, { turn_id: 30, text: 'what is the weather like in Lisbon?', interrupted: false }),
  ev('task_started', 7201, 'info', 'what is the weather like in Lisbon?', { kind: 'task_started', task_id: 'task-c', data: { source: 'user' } }),
  item('tool', 7202, {
    tool: 'web_search', task_id: 'task-c', title: 'Search: weather Lisbon', args: { query: 'weather Lisbon' },
    ok: true, declined: false, duration_s: 1.9, summary: '5 results', device: 'DEMO-DESKTOP',
    result: '{"ok": true, "results": []}', result_chars: 27, result_truncated: false, turn_id: 31, ended_at: at(7204),
  }),
  ev('task_finished', 7205, 'info', 'Done', { kind: 'task_finished', task_id: 'task-c', outcome: 'done', ok: true, data: { steps: 1, duration_s: 4, model: 'qwen2.5:7b', source: 'user' } }),
  item('assistant', 7206, { turn_id: 32, interrupted: false, meta: { triage: 'task', served_by: 'qwen2.5:7b', turn: 1 }, text: 'It is 19 degrees and sunny in Lisbon right now.' }),
]

const counts = (items, tasks) => ({
  messages: items.filter((i) => i.type === 'user' || i.type === 'assistant').length,
  tool_calls: items.filter((i) => i.type === 'tool').length,
  failed_tool_calls: items.filter((i) => i.type === 'tool' && i.ok === false && !i.declined).length,
  tasks,
  events: items.filter((i) => i.type === 'event').length,
  permission_prompts: items.filter((i) => i.tag === 'permission').length,
})
const perms = (items) => {
  const p = items.filter((i) => i.tag === 'permission')
  const c = (d) => p.filter((i) => i.decision === d).length
  return { prompts: p.length, approved: c('approved'), denied: c('denied'), timeout: c('timeout'), auto_scope: c('auto_scope'), pending: 0 }
}

const SESSIONS = [
  { id: S3, label: 'Weather in Lisbon', items: t3Items, tasks: 1, start: 7200, end: 7206, outcomes: { done: 1 }, status: 'open' },
  { id: S2, label: 'Greeting', items: t2Items, tasks: 0, start: 3600, end: 3601, outcomes: {}, status: 'closed' },
  { id: S1, label: 'Clean up old files', items: t1Items, tasks: 2, start: 0, end: 79, outcomes: { declined: 1, done: 1 }, status: 'closed' },
].map((s) => ({ ...s, transcript: {
  session_id: s.id, label: s.label, summary: null, status: s.status, started_at: at(s.start), last_active: at(s.end),
  duration_s: s.end - s.start, counts: counts(s.items, s.tasks), permissions: perms(s.items),
  tasks: [], items: s.items, full: false,
} }))

function sessionsList(q) {
  const needle = (q || '').toLowerCase()
  const rows = SESSIONS.filter((s) => !needle || s.label.toLowerCase().includes(needle) || s.items.some((i) => (i.text || '').toLowerCase().includes(needle)))
  return {
    sessions: rows.map((s) => {
      const first = s.items.find((i) => i.type === 'user')
      const c = s.transcript.counts
      return {
        session_id: s.id, label: s.label, preview: first?.text || '', status: s.status,
        started_at: at(s.start), last_active: at(s.end), duration_s: s.end - s.start,
        messages: c.messages, user_messages: s.items.filter((i) => i.type === 'user').length,
        tool_calls: c.tool_calls, tasks: s.tasks, failed_steps: c.failed_tool_calls, outcomes: s.outcomes,
        permissions: s.transcript.permissions,
      }
    }),
    total: rows.length, limit: 30, offset: 0,
  }
}

const toMd = (t) => {
  const out = [`# IRIS conversation: ${t.label}`, '', `- Session: \`${t.session_id}\``, '']
  for (const i of t.items) {
    if (i.type === 'user') out.push('**You**', '', `> ${i.text}`, '')
    else if (i.type === 'assistant') out.push('**IRIS**', '', `> ${i.text}`, '')
    else if (i.type === 'tool') out.push(`- tool: **${i.tool} · ${i.ok ? 'ok' : i.declined ? 'declined' : 'failed'}**`)
    else out.push(`- ${i.tag}: ${i.title}`)
  }
  return `${out.join('\n')}\n`
}

// Returns { status, type, body } or null when the path is not a log route.
function handle(pathname, searchParams) {
  if (!pathname.startsWith('/api/log')) return null
  const find = (id) => SESSIONS.find((s) => s.id === id || (id === 'last' && s === SESSIONS[0]))
  if (pathname === '/api/log/sessions') return { status: 200, body: sessionsList(searchParams.get('q')) }
  let m = pathname.match(/^\/api\/log\/sessions\/([^/]+)$/)
  if (m) {
    const s = find(decodeURIComponent(m[1]))
    return s ? { status: 200, body: s.transcript } : { status: 404, body: { error: 'session not found' } }
  }
  m = pathname.match(/^\/api\/log\/export\/([^/]+)$/)
  if (m) {
    const s = find(decodeURIComponent(m[1]))
    if (!s) return { status: 404, body: { error: 'session not found' } }
    return searchParams.get('format') === 'json'
      ? { status: 200, type: 'application/json', raw: JSON.stringify(s.transcript, null, 2) }
      : { status: 200, type: 'text/markdown', raw: toMd(s.transcript) }
  }
  m = pathname.match(/^\/api\/log\/turns\/(\d+)$/)
  if (m) return { status: 200, body: { id: Number(m[1]), tool: 'file_list', content: JSON.stringify({ ok: true, entries: Array.from({ length: 60 }, (_, i) => `file-${i}.txt`) }) } }
  if (pathname === '/api/log/tail') return { status: 200, body: { cursor: '40.90', items: [], latest_session_id: SESSIONS[0].id } }
  if (pathname === '/api/log/search') return { status: 200, body: { q: searchParams.get('q'), hits: [] } }
  return { status: 404, body: { error: 'not found' } }
}

module.exports = { handle }
