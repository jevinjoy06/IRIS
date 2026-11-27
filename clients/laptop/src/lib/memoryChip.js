// R3-07b: the "memory" chip on an answer that used remembered facts. Pure helpers (node-tested).

// Keep only well-formed items from the hub's `facts_used` list. An empty result means: render nothing.
export function normalizeFactsUsed(list) {
  if (!Array.isArray(list)) return []
  return list
    .filter((f) => f && Number.isInteger(f.id) && typeof f.text === 'string' && f.text.trim())
    .slice(0, 8)
    .map((f) => ({ id: f.id, text: f.text.slice(0, 200), provenance: typeof f.provenance === 'string' ? f.provenance.slice(0, 120) : '' }))
}

export function chipLabel(n) {
  return n === 1 ? 'memory: 1 thing' : `memory: ${n} things`
}

// "Forget" archives the fact (reversible from the Privacy center) rather than deleting it.
export const forgetRequest = (id) => ({ path: `/api/facts/${encodeURIComponent(id)}`, method: 'PATCH', body: { tier: 'archive' } })

export const factsUsedPath = (sessionId) => `/api/conversations/${encodeURIComponent(sessionId)}/facts_used`
