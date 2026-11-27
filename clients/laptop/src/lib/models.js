// Pure helpers for the Models view (kept free of React so node can test them).
const ROLE_ORDER = ['fast', 'agent', 'code', 'vision']

// GET /api/models (hub/models.py health()):
//   { roles: { fast: ['qwen3:4b-instruct', 'qwen2.5:7b'], ... },   primary first, then fallbacks
//     installed: ['name', ...],
//     loaded: [{ name, vram (bytes), expires_at }],
//     ok: bool (Ollama reachable), error?: string }
export function normalize(data) {
  if (!data || typeof data !== 'object') return null
  const asNames = (v) => (Array.isArray(v) ? v : typeof v === 'string' ? [v] : []).filter((n) => typeof n === 'string' && n)
  const installed = asNames(data.installed)
  const loaded = (Array.isArray(data.loaded) ? data.loaded : [])
    .map((m) => (typeof m === 'string' ? { name: m } : m))
    .filter((m) => m && typeof m.name === 'string')
  const loadedBy = new Map(loaded.map((m) => [m.name, m]))
  const rawRoles = data.roles && typeof data.roles === 'object' && !Array.isArray(data.roles) ? data.roles : {}
  const names = Object.keys(rawRoles)
  names.sort((a, b) => {
    const ia = ROLE_ORDER.indexOf(a)
    const ib = ROLE_ORDER.indexOf(b)
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b)
  })
  const roles = names.map((role) => {
    let chain = asNames(rawRoles[role])
    // hub/models.py models_for(): an empty code/fast role falls back to the agent chain.
    const inherited = chain.length === 0 && (role === 'code' || role === 'fast') && asNames(rawRoles.agent).length > 0
    if (inherited) chain = asNames(rawRoles.agent)
    return {
      role,
      inherited,
      primary: chain[0] || null,
      fallbacks: chain.slice(1),
      chain: chain.map((name) => ({ name, loaded: loadedBy.get(name) || null, installed: installed.includes(name) })),
    }
  })
  return { roles, installed, loaded, reachable: data.ok !== false, error: data.error || null }
}

export function fmtVram(bytes) {
  if (typeof bytes !== 'number' || !(bytes > 0)) return null
  const gb = bytes / 1024 ** 3
  return gb >= 1 ? `${gb.toFixed(1)} GB` : `${Math.round(bytes / 1024 ** 2)} MB`
}
