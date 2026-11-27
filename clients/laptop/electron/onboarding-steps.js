/* First-run wizard step machine (R2-12 W2). Pure and dependency free: loaded as a plain script by onboarding.html
 * (global `OnboardSteps`) and with require() by the tests. No network, no DOM, no secrets: the saved progress holds
 * only the step name, the chosen role and which steps are done, so a half-finished wizard resumes where it stopped. */
(function (root, factory) {
  const api = factory()
  if (typeof module === 'object' && module.exports) module.exports = api
  else root.OnboardSteps = api
})(typeof self !== 'undefined' ? self : this, function () {
  const KEY = 'iris.onboard.v2'
  const MAX_FACTS = 20
  const MAX_FACT = 300

  const LABELS = {
    role: 'This computer',
    findhub: 'Find your hub',
    pairing: 'Enter an address',
    runtime: 'Set up IRIS',
    ollama: 'Ollama',
    hardware: 'This PC',
    health: 'Health check',
    devices: 'Other devices',
    models: 'Models',
    connectors: 'Connectors',
    privacy: 'Privacy',
    about: 'About you',
    samples: 'Try it',
    done: 'All set',
  }
  // Hub PCs install the runtime and models; client PCs pair. Everything from connectors on is optional.
  // Hub path (SP-07 + R4-01c): runtime -> ollama -> hardware tier -> models -> health -> other devices. Remote path
  // (R4-02c): findhub (discover, safety words, code). `pairing` is the typed-address fallback: it is only entered
  // from findhub ("Enter an address instead") and is skipped by next()/back().
  const FLOW = { hub: ['role', 'runtime', 'ollama', 'hardware', 'models', 'health', 'devices', 'connectors', 'privacy', 'about', 'samples', 'done'],
                 remote: ['role', 'findhub', 'pairing', 'connectors', 'privacy', 'about', 'samples', 'done'] }
  const OPTIONAL = new Set(['devices', 'connectors', 'privacy', 'about', 'samples'])
  const ADVANCED = new Set(['pairing'])
  const ROLES = new Set(['hub', 'remote'])

  const SAMPLES = [
    'What is on my calendar today?',
    'Add "read chapter 4" to my tasks for tomorrow.',
    'Remind me in 20 minutes to stand up.',
    'Summarize this PDF',
    'What does my week look like?',
  ]

  const fresh = () => ({ v: 2, role: null, step: 'role', done: [] })

  function flow(role) {
    return FLOW[role] || ['role']
  }

  // Whatever was stored, return a state the machine can trust.
  function sanitize(raw) {
    let o = raw
    if (typeof o === 'string') {
      try { o = JSON.parse(o) } catch { return fresh() }
    }
    if (!o || typeof o !== 'object' || o.v !== 2) return fresh()
    const role = ROLES.has(o.role) ? o.role : null
    const steps = flow(role)
    const step = steps.includes(o.step) ? o.step : 'role'
    const done = (Array.isArray(o.done) ? o.done : []).filter((s) => steps.includes(s) && s !== 'done')
    return { v: 2, role, step: role ? step : 'role', done: [...new Set(done)] }
  }

  const serialize = (s) => JSON.stringify(sanitize(s))

  function complete(state, step) {
    const s = sanitize(state)
    return step && !s.done.includes(step) && step !== 'done' ? { ...s, done: [...s.done, step] } : s
  }

  // Choosing a role restarts the flow for that role (a changed mind never leaves stale steps behind).
  function chooseRole(state, role) {
    if (!ROLES.has(role)) return sanitize(state)
    return { v: 2, role, step: flow(role)[1], done: ['role'] }
  }

  function next(state) {
    const s = sanitize(state)
    const steps = flow(s.role)
    let j = steps.indexOf(s.step) + 1
    if (!ADVANCED.has(s.step)) while (j < steps.length - 1 && ADVANCED.has(steps[j])) j++
    return { ...complete(s, s.step), step: steps[Math.min(steps.length - 1, j)] }
  }

  function back(state) {
    const s = sanitize(state)
    const steps = flow(s.role)
    let j = steps.indexOf(s.step) - 1
    if (!ADVANCED.has(s.step)) while (j > 0 && ADVANCED.has(steps[j])) j--
    return { ...s, step: steps[Math.max(0, j)] }
  }

  // Jump to a step of the current flow (e.g. findhub -> the typed-address fallback). Unknown steps change nothing.
  function goTo(state, step) {
    const s = sanitize(state)
    return flow(s.role).includes(step) && s.role ? { ...s, step } : s
  }

  // Skipping is only allowed for the optional steps; it does not mark them done.
  function skip(state) {
    const s = sanitize(state)
    if (!OPTIONAL.has(s.step)) return s
    const steps = flow(s.role)
    return { ...s, step: steps[Math.min(steps.length - 1, steps.indexOf(s.step) + 1)] }
  }

  function progress(state) {
    const s = sanitize(state)
    return flow(s.role).filter((x) => x !== 'done' && (!ADVANCED.has(x) || x === s.step)).map((id) => ({
      id, label: LABELS[id], optional: OPTIONAL.has(id), current: id === s.step, done: s.done.includes(id),
    }))
  }

  // "About me": one fact per line, trimmed, de-duplicated, bounded. The hub re-checks all of it.
  function factsFromText(text) {
    const out = []
    for (const line of String(text || '').split(/\r?\n/)) {
      const t = line.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ').replace(/^[-*•]\s*/, '').replace(/\s+/g, ' ').trim()
      if (t && t.length <= MAX_FACT && !out.includes(t)) out.push(t)
      if (out.length >= MAX_FACTS) break
    }
    return out
  }

  // "What should IRIS call you?": same rule as the hub (hub/settings.py owner_name). Empty is valid (skips it).
  function cleanName(raw) {
    const value = String(raw == null ? '' : raw).replace(/\s+/g, ' ').trim()
    if (!value) return { ok: true, value: '', error: '' }
    if (value.length > 30) return { ok: false, value, error: 'Keep it under 31 characters.' }
    if (!/^\p{L}[\p{L} '.\-]*$/u.test(value)) return { ok: false, value, error: 'Use letters, spaces, apostrophes, hyphens or periods only.' }
    return { ok: true, value, error: '' }
  }

  // The hub checklist ({steps: {name: [{name,status,detail,hint}]}}) as plain rows for one wizard step.
  function checklistRows(checklist, step) {
    const items = checklist && checklist.steps && Array.isArray(checklist.steps[step]) ? checklist.steps[step] : []
    return items.slice(0, 12).map((c) => ({
      name: String(c.name || '').slice(0, 60), status: String(c.status || ''), ok: c.status === 'PASS' || c.status === 'INFO',
      text: String(c.detail || '').slice(0, 200), hint: c.hint ? String(c.hint).slice(0, 200) : '',
    }))
  }

  // ---- SP-07: disk precheck, hardware tier card, health gate -------------------------------------------------
  const NEED_GB = { runtime: 2, models: 30 }

  // Disk space before the runtime and model downloads. freeGb null (unreadable) never blocks.
  function diskCheck(freeGb, needGb) {
    if (freeGb == null || !Number.isFinite(freeGb)) return { ok: true, message: '' }
    if (freeGb >= needGb) return { ok: true, message: `${freeGb.toFixed(0)} GB free.` }
    return { ok: false, message: `IRIS needs about ${needGb} GB free for this step and this PC has ${freeGb.toFixed(1)} GB. Free some space, then check again.` }
  }

  // The tier card text from GET/CLI hardware data ({tier, info:{label,note,benchmarked,downloads,total_gb}, detected}).
  function tierCard(hw, chosen) {
    if (!hw || !hw.tiers) return null
    const detected = hw.tier
    const tier = chosen && hw.tiers[chosen] ? chosen : detected
    const info = hw.tiers[tier] || hw.info
    const order = ['T1', 'T2', 'T3', 'T4']
    const above = tier !== detected && order.includes(tier) && (detected === 'unsupported' || order.indexOf(tier) < order.indexOf(detected))
    const g = hw.detected && hw.detected.gpu
    const machine = g ? `${g.name}, ${Math.round(g.vram_gb)} GB graphics memory` : 'no usable graphics card'
    return {
      tier, detected, label: info.label, note: info.note, machine, totalGb: info.total_gb, downloads: info.downloads || [],
      unbenchmarked: info.benchmarked === false,
      warning: above ? 'This is more than this PC was detected to handle. IRIS may be slow or fail to load these models.' : '',
      unsupported: tier === 'unsupported',
    }
  }

  // The health checklist grouped as the design asks. A FAIL row blocks Finish; WARN/INFO rows never do.
  const HEALTH_GROUPS = [['system', 'Runtime'], ['models', 'Ollama and models'], ['pairing', 'Network'], ['privacy', 'Security'], ['connectors', 'Connectors']]
  function healthGate(checklist) {
    const groups = []
    const blocking = []
    for (const [step, label] of HEALTH_GROUPS) {
      const rows = checklistRows(checklist, step)
      if (!rows.length) continue
      groups.push({ label, rows })
      for (const r of rows) if (r.status === 'FAIL') blocking.push({ group: label, ...r })
    }
    return { groups, blocking, ok: blocking.length === 0 }
  }

  // ---- R4-02c: "Looking for your hub" (pure state machine; the code is never offered before the words are confirmed) ----
  const FH_CODE = /^[BCDFGHJKLMNPQRSTVWXZ]{8}$/
  const findhub = {
    init: () => ({ phase: 'scanning', hubs: [], tailscale: null, picked: null, wordsOk: false, sasWords: null }),
    found(st, res) {
      const hubs = res && Array.isArray(res.hubs) ? res.hubs.slice(0, 8) : []
      return { ...st, hubs, tailscale: (res && res.tailscale) || null, picked: hubs.length === 1 ? 0 : null, wordsOk: false, sasWords: null, phase: hubs.length === 1 ? 'code' : 'listed' }
    },
    pick: (st, i) => (Number.isInteger(i) && st.hubs[i] ? { ...st, picked: i, wordsOk: false, sasWords: null, phase: 'code' } : st),
    // R4-sec: the words are made from the hub key AND the code, so they exist only once the code is typed (a hub that
    // ground a keypair for the four public words cannot know them). `words` is what main computed; null = not shown yet.
    showWords(st, words) {
      if (st.picked == null || !st.hubs[st.picked]) return st
      const ok = Array.isArray(words) && words.length === 6 && words.every((w) => typeof w === 'string' && /^[a-z]{2,12}$/.test(w))
      return ok ? { ...st, sasWords: words, wordsOk: false, phase: 'words' } : { ...st, sasWords: null, wordsOk: false, phase: 'code' }
    },
    confirmWords(st, yes) {
      if (st.picked == null || !st.hubs[st.picked] || !st.sasWords) return st
      return yes === true ? { ...st, wordsOk: true, phase: 'ready' } : { ...st, wordsOk: false, sasWords: null, picked: null, phase: 'listed' }
    },
    // the code as typed or pasted: any case, dash or spaces; null when it is not 8 pairing letters
    cleanCode(raw) {
      const c = String(raw || '').toUpperCase().replace(/[^A-Z]/g, '')
      return FH_CODE.test(c) ? c : null
    },
    // Arguments for onboard:remote. null until a hub is picked, its words confirmed and a valid code typed.
    args(st, rawCode) {
      const hub = st.picked == null ? null : st.hubs[st.picked]
      const code = findhub.cleanCode(rawCode)
      if (!hub || !st.wordsOk || !code) return null
      return { hubUrl: hub.url, code, confirmedWords: st.sasWords, insecure: false }
    },
    // grouping for display while typing: BCDF-GHJK
    formatCode(raw) {
      const c = String(raw || '').toUpperCase().replace(/[^A-Z]/g, '').slice(0, 8)
      return c.length > 4 ? `${c.slice(0, 4)}-${c.slice(4)}` : c
    },
  }

  // R4-01c: what the "other devices" step shows for each Tailscale state of the hub PC.
  function devicesView(ra) {
    if (!ra) return { state: 'unknown', text: 'Could not read the network settings right now. You can turn this on later in Settings.', canToggle: false }
    if (ra.host_override) return { state: 'override', text: 'This PC was set up by hand to listen on a specific address, so the switch is off. Remove that setting to use it.', canToggle: false }
    if (ra.tailscale === 'missing') return { state: 'missing', text: 'Your devices talk to each other over Tailscale, a free private network. Nothing goes through the internet in the open.', canToggle: false, button: 'Get Tailscale' }
    if (ra.tailscale === 'signed_out') return { state: 'signed_out', text: 'Sign in to Tailscale from its icon near the clock, then come back.', canToggle: false }
    return { state: 'connected', text: ra.mode === 'tailscale' ? `Your laptop will find this PC as ${ra.display_name || 'IRIS'}.` : '', canToggle: true, on: ra.mode === 'tailscale', name: ra.display_name || 'IRIS' }
  }

  // R4-01c: the code the hub PC shows at the end of the wizard for the next device. Whatever the hub sent is checked
  // here and only the pieces the screen needs survive (the page shows them with textContent).
  function pairCodeView(t) {
    if (!t || typeof t !== 'object') return null
    const code = typeof t.code === 'string' && /^[A-Z]{4}-[A-Z]{4}$/.test(t.code) ? t.code : null
    const ok = (l, n) => (Array.isArray(l) && l.length === n && l.every((w) => typeof w === 'string' && /^[a-z]{2,12}$/.test(w)) ? l : null)
    const words = ok(t.pairing_words, 6) || ok(t.words, 4) // six words (this code + the hub key) first; an older hub only has four
    if (!code || !words) return null
    const name = typeof t.hub_display_name === 'string' ? t.hub_display_name.replace(/[\u0000-\u001f<>]/g, '').trim().slice(0, 64) : ''
    return { code, words, name: name || 'this PC', reachable: t.listening_beyond_loopback === true }
  }


  // ---- hub cards and the typed address (display only; the main process stays the authority on every rule) ----
  const ENV_LABEL = { staging: 'Staging', production: 'Production', dev: 'Dev' }
  // What one discovered hub shows: name, address WITH port, environment badge and the short key fingerprint, so two
  // hubs on one PC (live :7865 and staging :7866) can never be mixed up. Every field is plain text (textContent).
  function hubCard(h) {
    if (!h || typeof h !== 'object') return null
    let address = typeof h.address === 'string' && h.address ? h.address : ''
    if (!address && typeof h.url === 'string') {
      try { address = new URL(h.url.replace(/^ws/, 'http')).host } catch { address = '' }
    }
    const env = ['staging', 'production', 'dev'].includes(h.env) ? h.env : 'unknown'
    return { name: String(h.name || 'IRIS').slice(0, 40), address, env, envLabel: ENV_LABEL[env] || 'Unknown', badge: (ENV_LABEL[env] || 'Unknown').toUpperCase(), fingerprint: String(h.fingerprint || '') }
  }

  const privateHost = (host) => {
    const h = String(host || '').toLowerCase()
    if (h === 'localhost' || h === '::1' || /^127\./.test(h)) return true
    const m = /^100\.(\d{1,3})\.\d{1,3}\.\d{1,3}$/.exec(h)
    if (m) return Number(m[1]) >= 64 && Number(m[1]) <= 127
    return /^[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net$/.test(h) || h.startsWith('fd7a:115c:a1e0:')
  }
  // What the typed hub address will resolve to, shown BEFORE any code is sent: "100.64.0.5" -> port 7865 (default).
  function resolveAddress(raw, insecure) {
    let t = String(raw || '').trim().replace(/^["']|["']$/g, '')
    if (!t) return { ok: false, empty: true }
    if (!t.includes('://')) t = `ws://${t}`
    t = t.replace(/^http:/i, 'ws:').replace(/^https:/i, 'wss:')
    let u
    try { u = new URL(t) } catch { return { ok: false, error: 'That does not look like an address. Try something like 100.64.0.5.' } }
    if (!u.hostname || !/^wss?:$/.test(u.protocol)) return { ok: false, error: 'That does not look like an address. Try something like 100.64.0.5.' }
    const secure = u.protocol === 'wss:'
    const typedPort = Boolean(u.port)
    const port = u.port || (secure ? '443' : '7865')
    const host = u.hostname.includes(':') ? `[${u.hostname.replace(/^\[|\]$/g, '')}]` : u.hostname
    const plaintextRefused = !secure && !privateHost(u.hostname.replace(/^\[|\]$/g, '')) && !insecure
    return { ok: true, host, port, hostPort: `${host}:${port}`, defaulted: !typedPort, secure, plaintextRefused, stagingPort: port === '7866' }
  }

  return { KEY, LABELS, SAMPLES, MAX_FACTS, NEED_GB, fresh, flow, sanitize, serialize, complete, chooseRole, next, back, skip, goTo,
           progress, factsFromText, cleanName, checklistRows, diskCheck, tierCard, healthGate, findhub, devicesView, pairCodeView, hubCard, resolveAddress }
})
