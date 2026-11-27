// Extra mock-hub surface for the UI e2e suite (kept out of server.js so the scripted scenario stays readable).
//   GET  /status                              hub + Ollama health (mirrors hub/server.py /status; ollama.status ok|degraded)
//   POST /__mock/ollama?state=ok|degraded|stalled
//   GET  /api/doctor                          doctor-like checks (mirrors hub/api_proactive.py)
//   POST /__mock/fail?path=/api/tasks&mode=500|401|403|timeout|404   inject a REST failure; mode=off clears one, no path clears all
//   POST /__mock/big?n=500                    grow tasks/facts/conversations to n rows
//   POST /__mock/resolve_confirm?id=...       broadcast confirm_resolved (approved on another device)
//   POST /__mock/proactive?level=&title=&body=&reason=&group=   push a proactive card
//   POST /__mock/reset                        restore fixtures, clear failures, scenario ok
//   facts: GET/POST/PATCH/DELETE /api/facts[/id], conversations: DELETE /api/conversations/:id
const RESTART_FIX =
  "Restart Ollama: in PowerShell run  Stop-Process -Name 'ollama app','ollama' -Force ; Start-Process \"$env:LOCALAPPDATA\\Programs\\Ollama\\ollama app.exe\"  (if http://localhost:11434 still does not answer, run  ollama serve  in a terminal), then check with  ollama ps ."

module.exports = function makeExtras(ctx) {
  const failures = new Map() // path -> mode
  let ollama = 'ok'
  let nextFact = 5000
  const snap = () => ({
    status: ollama === 'ok' ? 'ok' : 'degraded',
    reason: ollama === 'ok' ? '' : ollama === 'stalled' ? 'a model swap hung while loading gpt-oss:20b' : 'canary generate timed out after 20s',
    since: ollama === 'ok' ? null : Date.now() / 1000 - 95,
    stalled_models: ollama === 'stalled' ? ['gpt-oss:20b'] : [],
    canary: null,
    auto_restart: false,
    restarts: 0,
    fix: ollama === 'ok' ? '' : RESTART_FIX,
  })
  const down = () => ctx.scenario() === 'ollama_down'
  const doctor = () => ({
    summary: { pass: 9, warn: 1, fail: down() ? 1 : 0, info: 2 },
    checks: [
      { name: 'Python', status: 'PASS', detail: '3.13.1', hint: '' },
      { name: 'Ollama', status: down() ? 'FAIL' : 'PASS', detail: down() ? 'not reachable at http://localhost:11434' : 'v0.12 at http://localhost:11434, 4 model(s) installed', hint: 'Install Ollama from ollama.com, then run: ollama serve' },
      { name: 'Voice libraries', status: 'PASS', detail: 'onnxruntime, sounddevice', hint: '' },
      { name: 'Voice models', status: ctx.scenario() === 'no_voice' ? 'WARN' : 'PASS', detail: ctx.scenario() === 'no_voice' ? 'Kokoro voice model not downloaded' : 'Kokoro + Moonshine present', hint: 'Run: python scripts/fetch_voice_models.py' },
      { name: 'Google', status: ctx.scenario() === 'google_off' ? 'INFO' : ctx.scenario() === 'google_expired' ? 'WARN' : 'PASS', detail: ctx.scenario() === 'google_off' ? 'not set up (optional: calendar and email)' : ctx.scenario() === 'google_expired' ? 'credentials found but not signed in' : 'connected (read-only calendar and email)', hint: 'Run: python scripts/google_auth.py' },
    ],
  })
  const reset = () => {
    failures.clear()
    ollama = 'ok'
    ctx.setScenario('ok')
    ctx.resetFixtures()
  }

  // Called for every request; returns true when it answered.
  return function handle(req, res, url, json, readBody) {
    const p = url.pathname
    const q = url.searchParams
    const done = (code, body) => { json(code, body); return true }
    if (p === '/__mock/ollama' && req.method === 'POST') { ollama = q.get('state') || 'ok'; return done(200, { ok: true, ollama }) }
    if (p === '/__mock/reset' && req.method === 'POST') { reset(); return done(200, { ok: true }) }
    if (p === '/__mock/fail' && req.method === 'POST') {
      const path = q.get('path')
      const mode = q.get('mode') || '500'
      if (!path) failures.clear()
      else if (mode === 'off') failures.delete(path)
      else failures.set(path, mode)
      return done(200, { ok: true, failures: [...failures] })
    }
    if (p === '/__mock/big' && req.method === 'POST') { ctx.big(Number(q.get('n') || 500)); return done(200, { ok: true }) }
    if (p === '/__mock/resolve_confirm' && req.method === 'POST') { ctx.broadcast({ type: 'confirm_resolved', request_id: q.get('id') }); return done(200, { ok: true }) }
    if (p === '/__mock/proactive' && req.method === 'POST') {
      ctx.broadcast({
        type: 'proactive',
        card: {
          id: ctx.uid('card'),
          ts: new Date().toISOString(),
          level: q.get('level') || 'suggest',
          title: q.get('title') || 'Something worth knowing',
          body: q.get('body') || 'A short body.',
          reason: q.get('reason') || 'you have not looked at this in a while',
          actions: [{ id: 'do', label: 'Do it' }],
          group: q.get('group') || undefined,
        },
      })
      return done(200, { ok: true })
    }
    if (!(p.startsWith('/api/') || p === '/status')) return false
    const mode = failures.get(p) || [...failures].find(([k]) => k.endsWith('*') && p.startsWith(k.slice(0, -1)))?.[1]
    if (mode) {
      if (mode === 'timeout') { setTimeout(() => json(504, { error: 'gateway timeout' }), 12000); return true }
      const code = Number(mode) || 500
      return done(code, { error: code === 401 ? 'unauthorized' : code === 403 ? 'forbidden: admin scope required' : 'internal error' })
    }
    if (p === '/status') return done(200, { connected_clients: 2, model: 'gpt-oss:20b', roles: ctx.roles, ollama_url: 'http://localhost:11434/v1', ollama: snap(), version: '1.0.0', protocol: 1 })
    if (p === '/api/doctor') return done(200, doctor())
    if (p === '/api/livecams') {
      const yt = (id, name, place) => ({ id, name, place, region: 'Test', kind: 'youtube-live', provider: 'Test (YouTube)', url: 'https://www.youtube.com/watch?v=ROboUHfPUrU', play_url: 'https://www.youtube-nocookie.com/embed/ROboUHfPUrU?controls=0&enablejsapi=1', origin: 'https://www.youtube-nocookie.com', tags: ['space'], proxy: false, owner: false })
      return done(200, { cams: [yt('iss-test', 'ISS test view', 'Low Earth orbit'), yt('pen-test', 'Penguins test', 'Monterey')], origins: { 'frame-src': ['https://www.youtube-nocookie.com'], 'media-src': [], 'connect-src': [] } })
    }
    const fm = p.match(/^\/api\/facts(?:\/(\d+))?$/)
    if (fm) {
      const F = ctx.facts
      const id = fm[1] && Number(fm[1])
      if (req.method === 'GET' && !id) return done(200, F)
      if (req.method === 'POST' && !id) {
        readBody((b) => {
          const f = { id: nextFact++, tier: b.tier || 'relevant', content: b.content || '', importance: b.importance ?? 0.5, tags: JSON.stringify(b.tags || []), source: 'user_said' }
          F.push(f)
          json(201, f)
        })
        return true
      }
      const i = F.findIndex((x) => x.id === id)
      if (i < 0) return done(404, { error: 'Fact not found' })
      if (req.method === 'GET') return done(200, F[i])
      if (req.method === 'DELETE') { F.splice(i, 1); return done(200, { success: true }) }
      if (req.method === 'PATCH') {
        readBody((b) => {
          Object.assign(F[i], b.tags ? { ...b, tags: JSON.stringify(b.tags) } : b)
          json(200, F[i])
        })
        return true
      }
    }
    const cm = p.match(/^\/api\/conversations\/([^/]+)$/)
    if (cm && req.method === 'GET') {
      const turns = ctx.thread.map((t, i) => ({ id: i + 1, role: t.role, content: t.text, tool_name: null, created_at: t.at, device: t.device }))
      return done(200, turns)
    }
    if (cm && req.method === 'DELETE') {
      const ok = ctx.deleteConversation(decodeURIComponent(cm[1]))
      return done(ok ? 200 : 404, ok ? { deleted_turns: 4 } : { error: 'Session not found' })
    }
    return false
  }
}
