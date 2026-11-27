// Hub + Ollama health for the status strip. Pure: takes the raw /status and /api/system payloads.
//
// /status (hub/server.py): { connected_clients, model, roles, ollama: { status: 'ok'|'degraded', reason,
//   stalled_models, fix, since, auto_restart, restarts } }.  Older hubs have no `ollama` key -> 'unknown'.

// level: 'ok' | 'degraded' | 'down' | 'unknown'
export function ollamaHealth(status, modelsOk = true) {
  const o = status && typeof status === 'object' ? status.ollama : null
  if (!o || typeof o !== 'object') {
    return modelsOk === false ? { level: 'down', label: 'Ollama is not running', detail: 'The hub cannot reach Ollama.', fix: 'Start it with: ollama serve', stalled: [] } : { level: 'unknown', label: 'Ollama status unknown', detail: '', fix: '', stalled: [] }
  }
  const stalled = Array.isArray(o.stalled_models) ? o.stalled_models.filter((x) => typeof x === 'string') : []
  if (o.status === 'degraded' || stalled.length) {
    const label = stalled.length ? `Ollama is stalled (${stalled.join(', ')})` : 'Ollama is degraded'
    return { level: 'degraded', label, detail: typeof o.reason === 'string' ? o.reason : '', fix: typeof o.fix === 'string' ? o.fix : '', stalled, since: o.since || null }
  }
  return { level: 'ok', label: 'Ollama is responding', detail: '', fix: '', stalled: [] }
}

// Pull the first runnable command out of the hub's fix text so it can be copied on its own.
// Recognises the "run  <cmd>  (" / "run  <cmd> ;" shape the hub uses; falls back to the full text.
export function copyableFix(fix) {
  const s = String(fix || '')
  const m = s.match(/in PowerShell run\s{1,3}(.+?)\s{2}\(/) || s.match(/run\s{1,3}(ollama serve)\s{1,3}in/)
  return m ? m[1].trim() : s
}

export function gpuBusy(system) {
  const g = system && typeof system === 'object' ? system.gpu : null
  if (!g || typeof g.utilization_percent !== 'number') return null
  return { pct: Math.round(g.utilization_percent), busy: g.utilization_percent >= 60, name: g.name || 'GPU' }
}

// One summary the strip renders: tone drives the dot colour.
export function summarize({ connected, status, models, system, devices, unread }) {
  const o = ollamaHealth(status, models ? models.reachable : true)
  const online = Array.isArray(devices) ? devices.length : 0
  const gpu = gpuBusy(system)
  const model = (status && typeof status.model === 'string' && status.model) || (models && models.roles && models.roles[0] && models.roles[0].primary) || ''
  let tone = 'ok'
  let hub = 'Hub connected'
  if (!connected) {
    tone = 'down'
    hub = 'Hub unreachable'
  } else if (o.level === 'down' || o.level === 'degraded') tone = o.level === 'down' ? 'down' : 'warn'
  const env = status && typeof status.env === 'string' ? status.env : ''
  return { tone, hub, linkDown: !connected, ollama: o, online, gpu, model, unread: unread || 0, env }
}
