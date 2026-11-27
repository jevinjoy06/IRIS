// Conversation helpers: search, pins, export. Pure (storage is passed in) so node can test them.

const PIN_KEY = 'iris.pins'

export function loadPins(storage) {
  try {
    const v = JSON.parse(storage?.getItem(PIN_KEY) || '[]')
    return Array.isArray(v) ? v.filter((x) => typeof x === 'string').slice(0, 200) : []
  } catch {
    return []
  }
}

export function savePins(storage, pins) {
  try {
    storage?.setItem(PIN_KEY, JSON.stringify(pins.slice(0, 200)))
  } catch {
    /* storage unavailable: pins last for this session only */
  }
}

export const togglePin = (pins, id) => (pins.includes(id) ? pins.filter((x) => x !== id) : [id, ...pins])

export const titleOf = (c) => String(c?.label || c?.first_message || 'Untitled conversation')

// Pinned first (in pin order), then the hub's order. Search matches title, first message and device names.
export function listConversations(items, { q = '', pins = [] } = {}) {
  const needle = String(q).trim().toLowerCase()
  const hit = (c) => !needle || `${titleOf(c)} ${c.first_message || ''} ${(c.devices || []).join(' ')}`.toLowerCase().includes(needle)
  const kept = (items || []).filter(hit)
  const pinned = pins.map((id) => kept.find((c) => c.session_id === id)).filter(Boolean)
  const rest = kept.filter((c) => !pins.includes(c.session_id))
  return { pinned, rest }
}

// Hub turns ({role, content, tool_name, created_at, device}) -> readable turns, tool chatter dropped.
export function visibleTurns(turns) {
  return (Array.isArray(turns) ? turns : [])
    .filter((t) => t && (t.role === 'user' || t.role === 'assistant') && !t.tool_name && String(t.content ?? '').trim())
    .map((t) => ({ role: t.role, text: String(t.content), device: t.device || null, at: t.created_at || null }))
}

const who = (t) => (t.role === 'user' ? (t.device ? `You (${t.device})` : 'You') : 'IRIS')

export function toMarkdown(title, turns) {
  const lines = [`# ${String(title).replace(/\n/g, ' ')}`, '']
  for (const t of visibleTurns(turns)) lines.push(`**${who(t)}**${t.at ? ` · ${t.at}` : ''}`, '', t.text, '')
  return lines.join('\n').replace(/\n{3,}/g, '\n\n').trimEnd() + '\n'
}

export function toJson(conv, turns) {
  return JSON.stringify({ session_id: conv.session_id, title: titleOf(conv), exported_at: new Date().toISOString(), turns: visibleTurns(turns) }, null, 2) + '\n'
}

export const safeFilename = (title, ext) => `${String(title).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 48) || 'conversation'}.${ext}`

// For retry / edit-and-resend: the user text that produced assistant turn `index` of `thread`.
export function promptBefore(thread, index) {
  for (let i = index - 1; i >= 0; i--) if (thread[i]?.role === 'user') return thread[i].text
  return null
}
