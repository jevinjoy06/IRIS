// Presentation logic for the "Integrations (MCP)" settings section. Pure functions
// so they can be unit-tested without React.

export const STATUS_TONE = { connected: 'ok', connecting: 'info', failed: 'fail', disabled: 'plain' }

export function statusTone(status) {
  return STATUS_TONE[status] || 'plain'
}

// How a tool is gated: 'asks' = needs a confirmation every time, 'auto' = the user
// marked it readonly in mcp.json, 'blocked' = on the deny list (never offered).
export function gatingLabel(gating) {
  if (gating === 'auto') return 'auto'
  if (gating === 'blocked') return 'blocked'
  return 'asks' // anything unknown fails closed
}

export function gatingTone(gating) {
  return gating === 'auto' ? 'info' : gating === 'blocked' ? 'plain' : 'warn'
}

export function trustLabel(trust) {
  return trust === 'trusted-readonly' ? 'trusted (read-only)' : 'untrusted'
}

// Normalise the /api/mcp payload; tolerates a missing/older hub.
export function normalizeMcp(data) {
  const servers = Array.isArray(data?.servers) ? data.servers : []
  return {
    enabled: data?.enabled !== false,
    servers: servers.map((s) => ({
      name: String(s.name ?? ''),
      transport: s.transport || 'stdio',
      status: s.status || 'failed',
      enabled: s.enabled !== false,
      trust: s.trust || 'untrusted',
      toolCount: Number.isFinite(s.tool_count) ? s.tool_count : 0,
      lastError: s.last_error || '',
      tools: Array.isArray(s.tools) ? s.tools : [],
    })),
  }
}

export function toolSummary(server) {
  const asks = server.tools.filter((t) => gatingLabel(t.gating) === 'asks').length
  const auto = server.tools.filter((t) => t.gating === 'auto').length
  const parts = [`${server.toolCount} tool${server.toolCount === 1 ? '' : 's'}`]
  if (auto) parts.push(`${auto} auto`)
  if (asks) parts.push(`${asks} ask`)
  return parts.join(' · ')
}
