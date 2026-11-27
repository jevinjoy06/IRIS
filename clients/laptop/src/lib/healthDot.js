// The status dot: one glance, one word, never colour alone. Pure so node can test it.
// level 'block' (red) = IRIS cannot do its job; 'warn' (yellow) = works but needs attention; none = fine (green).
export const DOT = {
  offline: { id: 'offline', tone: 'idle', label: 'Not connected', words: 'IRIS is not connected to the hub.' },
  problem: { id: 'problem', tone: 'bad', label: 'Problem', words: 'Something is stopping IRIS from working.' },
  attention: { id: 'attention', tone: 'warn', label: 'Needs attention', words: 'IRIS works, but something needs a look.' },
  ok: { id: 'ok', tone: 'ok', label: 'All good', words: 'IRIS is working.' },
}

// R4-05b: the hub's /api/health summary (seven checks, plain-language words) becomes issues for the dot. The hub only
// reports what is wrong on ITS side; "this device cannot reach the hub" is the client's own finding (not connected).
export function summaryIssues(summary) {
  const checks = Array.isArray(summary?.checks) ? summary.checks : []
  return checks
    .filter((c) => c && (c.state === 'bad' || c.state === 'warn') && typeof c.words === 'string')
    .map((c) => ({ id: `hub-${String(c.id)}`, level: c.state === 'bad' ? 'block' : 'warn', side: String(c.side || 'hub'), title: SIDE_TITLE[c.side] || 'The hub needs a look', body: c.words }))
}

const SIDE_TITLE = {
  model: 'The model runner (Ollama) is down',
  disk: 'The hub PC is low on disk space',
  memory: 'IRIS’s memory file has a problem',
  backup: 'Backups need attention',
  hub: 'The hub has a problem',
}

// Which side is down, in one sentence. Not connected: the LINK from this device (the hub PC itself may be fine).
// Connected: the hub answered, so any problem is on the hub PC or in a service it uses.
export function sideDown({ connected, summary }) {
  if (!connected) return { side: 'link', text: 'This device can’t reach the hub. The hub PC itself may be fine: check that it is on and that Tailscale is connected on both.' }
  const bad = (Array.isArray(summary?.checks) ? summary.checks : []).find((c) => c.state === 'bad')
  if (!bad) return null
  return { side: String(bad.side || 'hub'), text: `This device is connected to the hub. ${bad.words}` }
}

export function dotState({ connected, issues = [], summary = null }) {
  const real = [...issues, ...summaryIssues(connected ? summary : null)].filter((i) => i.level !== 'info')
  if (real.some((i) => i.level === 'block')) return connected ? DOT.problem : DOT.offline
  if (!connected) return DOT.offline
  if (real.length) return DOT.attention
  return DOT.ok
}

// Short, plain list for the Help "Check IRIS" result: title and body only (never the technical hint).
export function checkSummary(issues) {
  const real = issues.filter((i) => i.level !== 'info')
  if (!real.length) return { ok: true, lines: [] }
  return { ok: false, lines: real.map((i) => ({ title: i.title, body: i.body })) }
}
