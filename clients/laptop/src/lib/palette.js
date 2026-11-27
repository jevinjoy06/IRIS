// Command palette ranking + item builders. Pure so node can test it.
//
// An item: { id, group, title, hint?, keywords?, run: string|fn, danger?, disabled? }.
// Groups render in GROUP_ORDER; within a group, the best score wins.

export const GROUP_ORDER = ['Go to', 'Actions', 'Tasks', 'Conversations', 'Memory', 'Settings']

const norm = (s) => String(s ?? '').toLowerCase().normalize('NFKD').replace(/[̀-ͯ]/g, '')

// Higher is better; -1 means no match. Every whitespace-separated token must match.
export function score(query, item) {
  const q = norm(query).trim()
  if (!q) return 0
  const title = norm(item.title)
  const rest = norm([item.hint, item.keywords, item.group].filter(Boolean).join(' '))
  let total = 0
  for (const tok of q.split(/\s+/)) {
    let s = -1
    if (title.startsWith(tok)) s = 6
    else if (title.split(/[^a-z0-9\u0080-￿]+/).some((w) => w.startsWith(tok))) s = 4
    else if (title.includes(tok)) s = 3
    else if (rest.includes(tok)) s = 1.5
    else if (tok.length >= 3 && title.length <= 40 && isSubsequence(tok, title)) s = 0.5
    if (s < 0) return -1
    total += s
  }
  return total
}

function isSubsequence(needle, hay) {
  let i = 0
  for (const ch of hay) if (ch === needle[i] && ++i === needle.length) return true
  return false
}

// Returns items sorted by (group order, score desc). With an empty query, the original order is kept.
export function rank(query, items, { perGroup = 6, total = 40 } = {}) {
  const q = String(query ?? '').trim()
  const scored = items
    .map((it, i) => ({ it, i, s: score(q, it) }))
    .filter((x) => x.s >= 0)
  if (!q) {
    const out = scored.filter((x) => x.it.group === 'Go to' || x.it.group === 'Actions')
    return out.map((x) => x.it)
  }
  scored.sort((a, b) => groupIdx(a.it.group) - groupIdx(b.it.group) || b.s - a.s || a.i - b.i)
  const counts = new Map()
  const out = []
  for (const x of scored) {
    const n = counts.get(x.it.group) || 0
    if (n >= perGroup) continue
    counts.set(x.it.group, n + 1)
    out.push(x.it)
    if (out.length >= total) break
  }
  return out
}

const groupIdx = (g) => {
  const i = GROUP_ORDER.indexOf(g)
  return i < 0 ? 99 : i
}

// Settings index: what can be found by name, and which view it lives in.
export const SETTINGS_INDEX = [
  { title: 'What should IRIS call you?', keywords: 'name owner call me nickname first name', view: 'settings' },
  { title: 'Quiet mode', keywords: 'notifications proactive mute do not disturb', view: 'settings' },
  { title: 'Start in Command Center', keywords: 'startup default mode ambient', view: 'settings' },
  { title: 'Theme', keywords: 'light dark appearance color scheme', view: 'settings' },
  { title: 'Text size', keywords: 'font scale zoom larger smaller', view: 'settings' },
  { title: 'Devices & access', keywords: 'pair approve revoke grants oauth token', view: 'settings' },
  { title: 'Integrations (MCP)', keywords: 'mcp servers tools github files', view: 'settings' },
  { title: 'Connections', keywords: 'google microsoft github accounts connect sign in calendar mail local-only egress', view: 'connections' },
  { title: 'Local-only mode', keywords: 'offline privacy cloud egress block data leaves', view: 'connections' },
  { title: 'Autonomy', keywords: 'levels permissions kill switch standing', view: 'settings' },
  { title: 'Hub address', keywords: 'url tailscale lan config', view: 'settings' },
]

export function navItems(nav) {
  return nav.map(([id, label]) => ({ id: `go:${id}`, group: 'Go to', title: label, hint: `Open ${label}`, run: { view: id } }))
}

export function taskItems(tasks) {
  return (tasks || []).slice(0, 60).map((t) => ({ id: `task:${t.id}`, group: 'Tasks', title: String(t.title || 'Task'), hint: t.status, run: { view: 'tasks', task: t.id } }))
}

export function conversationItems(list) {
  return (list || []).slice(0, 200).map((c) => ({
    id: `conv:${c.session_id}`,
    group: 'Conversations',
    title: String(c.label || c.first_message || 'Untitled conversation'),
    hint: c.live ? 'live' : `${c.turn_count ?? 0} turns`,
    keywords: c.first_message || '',
    run: { view: 'conversations', q: String(c.label || c.first_message || '').slice(0, 60) },
  }))
}

export function factItems(list) {
  return (list || []).slice(0, 400).map((f) => ({
    id: `fact:${f.id}`,
    group: 'Memory',
    title: String(f.content || f.fact || f.text || '').slice(0, 140) || '(empty note)',
    hint: f.tier || '',
    run: { view: 'memory', q: String(f.content || '').slice(0, 40) },
  }))
}

export function settingItems() {
  return SETTINGS_INDEX.map((s) => ({ id: `set:${s.title}`, group: 'Settings', title: s.title, keywords: s.keywords, hint: 'Settings', run: { view: s.view, scrollTo: s.title } }))
}

// "LIVE-TEST" conversations the live device check leaves behind (hub/logcli purge --label LIVE-TEST).
export const TEST_LABEL = /^LIVE-TEST/i
export const isTestSession = (s) => TEST_LABEL.test(String(s?.label || s?.title || ''))
