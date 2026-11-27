// Mock of the connector REST surface (hub/api_connectors.py) for UI development and e2e.
//   GET   /api/connectors                      { local_only, connectors: [...] }
//   GET   /api/connectors/audit?limit=         recent calls
//   POST  /api/connectors/:id/connect/start    { write } -> ConnectStart (flow device | loopback | paste_url | api_key)
//   POST  /api/connectors/:id/connect/finish   { state, redirect_url?, api_key? } -> pending | connected | { error: { code } }
//   POST  /api/connectors/:id/disconnect       PATCH /api/connectors/:id  { enabled, capabilities, tools }   POST .../test
//   PATCH /api/connectors                      { local_only?, enabled? }  (hub/api_connectors.py patch_global)
//   PATCH /:id also accepts { capabilities: { name: { read, write } }, tools: { tool: 'auto|ask|never' } } (UI contract, see docs/connectors/UI.md)
//   POST  /__mock/connect_mode?id=&flow=&outcome=&expires=    choose the next connect flow and how it ends
//   POST  /__mock/connectors?name=default|expired|degraded|empty|missing   preset states
//   POST  /__mock/confirm_connector?kind=calendar|email|doc|long_email|json_command   a connector-write approval card
const RISK = ['auto', 'ask', 'never']
const ago = (s) => Date.now() / 1000 - s // unix seconds, like the hub

const T = (name, cap, capability, risk) => ({ name, cap, capability, risk: risk || (cap === 'write' ? 'ask' : 'auto'), description: '' })
const CAP = (name, label, write) => ({ name, label, write_scopes: write ? [name + '.write'] : [], read_scopes: [name + '.read'], read: true, write: false, write_granted: false })

function fixtures() {
  return [
    {
      id: 'google', name: 'Google', provider: 'google', auth: 'oauth_loopback', state: 'healthy', enabled: true, account: 'student@example.com',
      egress: { class: 'cloud', disclosure: 'Calendar events and Gmail message text you ask about are sent to Google (googleapis.com). When you approve a change, the new event or message is sent too.' },
      capabilities: [CAP('calendar', 'Calendar', true), CAP('mail', 'Gmail', true), CAP('drive', 'Docs', true)],
      tools: [T('google_list_events', 'read', 'calendar'), T('google_create_event', 'write', 'calendar'), T('google_search_mail', 'read', 'mail'), T('google_send_mail', 'write', 'mail'), T('google_append_doc', 'write', 'drive')],
      last_ok: ago(95), last_error: '', fix_hint: '',
    },
    {
      id: 'microsoft', name: 'Microsoft 365', provider: 'microsoft', auth: 'oauth_device', state: 'disconnected', enabled: true, account: '',
      egress: { class: 'cloud', disclosure: 'Outlook mail, calendar and OneDrive items you ask about are sent to Microsoft (graph.microsoft.com). Approved changes are sent too.' },
      capabilities: [CAP('calendar', 'Outlook calendar', true), CAP('mail', 'Outlook mail', true), CAP('files', 'OneDrive files', false)],
      tools: [T('microsoft_list_events', 'read', 'calendar'), T('microsoft_create_event', 'write', 'calendar'), T('microsoft_search_mail', 'read', 'mail')],
      last_ok: null, last_error: '', fix_hint: '',
    },
    {
      id: 'github', name: 'GitHub', provider: 'github', auth: 'api_key', state: 'healthy', enabled: true, account: 'octo-student',
      egress: { class: 'cloud', disclosure: 'Notification and issue text you ask about is fetched from GitHub with your sign-in. Comments you approve are sent to GitHub.' },
      capabilities: [CAP('notifications', 'Notifications', false), CAP('issues', 'Issues and pull requests', true)],
      tools: [T('github_notifications', 'read', 'notifications'), T('github_comment', 'write', 'issues')],
      last_ok: ago(240), last_error: '', fix_hint: '',
    },
  ]
}

// What the hub's ConnectorError messages say (plain text, no code): the UI recognises these by meaning.
const OUTCOME_TEXT = {
  consent_required: 'The consent screen was closed without granting the requested access.',
  admin_approval_required: 'Your organisation needs an administrator to approve this app before it can connect.',
  expired: 'The sign-in expired before it was completed.',
  denied: 'Access was denied on the provider page.',
}

const AUDIT = () => [
  { ts: ago(40), connector: 'google', tool: 'google_list_events', cap: 'read', decision: 'allow', actor: 'agent' },
  { ts: ago(400), connector: 'google', tool: 'google_create_event', cap: 'write', decision: 'ask', actor: 'agent' },
  { ts: ago(402), connector: 'google', tool: 'google_create_event', cap: 'write', decision: 'approved', actor: 'user' },
  { ts: ago(3000), connector: 'google', tool: 'google_search_mail', cap: 'read', decision: 'allow', actor: 'proactive' },
  { ts: ago(5000), connector: 'github', tool: 'github_notifications', cap: 'read', decision: 'allow', actor: 'proactive' },
  { ts: ago(9000), connector: 'google', tool: 'google_send_mail', cap: 'write', decision: 'deny', actor: 'user' },
]

module.exports = function makeConnectors(ctx) {
  let conns = fixtures()
  let localOnly = false
  let audit = AUDIT()
  let missing = false
  let empty = false
  const flows = {} // id -> { flow, outcome, expires }
  const sessions = new Map() // state -> { id, write, polls, flow }
  const find = (id) => conns.find((c) => c.id === id)
  const cloud = (c) => c.egress.class !== 'local'

  const PROVIDER = { google: 'Google', microsoft: 'Microsoft', github: 'GitHub' }
  const view = (c) => ({
    ...c,
    state: localOnly && cloud(c) ? 'blocked' : c.state,
    blocked_reason: localOnly && cloud(c) ? 'Local-only mode is on: cloud connectors are paused.' : null,
    connected: c.state === 'healthy' || c.state === 'degraded' || c.state === 'needs_reconnect',
    egress_text: `Sends to ${PROVIDER[c.provider] || c.provider}: ${c.egress.disclosure} The model itself runs locally.`,
    capabilities_granted: c.state === 'disconnected' ? [] : c.capabilities.filter((x) => x.read).map((x) => x.name),
    write_capabilities: c.capabilities.filter((x) => x.write).map((x) => x.name),
    health: { state: c.state, last_ok: c.last_ok, last_error: c.last_error || null },
    tools: c.tools,
    capabilities: c.capabilities.map((x) => ({ ...x })),
  })
  const reset = () => { conns = fixtures(); localOnly = false; audit = AUDIT(); missing = false; empty = false; for (const k of Object.keys(flows)) delete flows[k]; sessions.clear() }
  const log = (c, tool, cap, decision, actor = 'user') => audit.unshift({ ts: Date.now() / 1000, connector: c.id, tool, cap, decision: decision.toUpperCase(), ok: true, actor })

  const handle = (req, res, url, json, readBody) => {
    const p = url.pathname
    if (p === '/__mock/connect_mode' && req.method === 'POST') {
      const q = url.searchParams
      flows[q.get('id')] = { flow: q.get('flow') || 'device', outcome: q.get('outcome') || 'ok', expires: Number(q.get('expires') || 900) }
      return json(200, { ok: true }), true
    }
    if (p === '/__mock/connectors' && req.method === 'POST') {
      const name = url.searchParams.get('name') || 'default'
      reset()
      const g = find('google'), gh = find('github'), ms = find('microsoft')
      if (name === 'expired') { g.state = 'needs_reconnect'; g.last_error = 'Google rejected the saved sign-in (invalid_grant). This happens when a Google app is in testing mode for 7 days or you revoked access.'; g.fix_hint = 'Press Reconnect and sign in again; it takes about 20 seconds.' }
      if (name === 'degraded') { g.state = 'degraded'; g.last_error = 'Google is answering slowly (3 timeouts in 10 minutes).' }
      if (name === 'disabled') { g.enabled = false; g.state = 'disabled' }
      if (name === 'writes') { for (const c of g.capabilities) c.write = true, c.write_granted = true }
      if (name === 'all_connected') { ms.state = 'healthy'; ms.account = 'student@uni.example.edu'; ms.last_ok = ago(30); gh.expires_in_days = 1 }
      if (name === 'missing') missing = true
      if (name === 'empty') empty = true
      return json(200, { ok: true }), true
    }
    if (p === '/__mock/confirm_connector' && req.method === 'POST') {
      const kind = url.searchParams.get('kind') || 'calendar'
      const id = ctx.uid('confirm')
      const base = { type: 'confirm_required', request_id: id, target_device: 'hub', risk: 'outbound', scopes: ['once'] }
      const body = 'Hi all,\n' + 'Here is the agenda for Thursday. '.repeat(12) + '\n\nSection 2\n' + 'Please read the attached notes before we meet. '.repeat(14) + '\n\nSection 3\n' + 'Action items from last week are listed below. '.repeat(10) + '\n\nThanks,\nAlex'
      const msgs = {
        calendar: { tool: 'google_create_event', reason: 'This adds an event to your calendar and sends an invitation to 2 people.', preview: { kind: 'calendar', account: 'student@example.com', title: 'Analysis study group', start: '2026-11-21T15:00:00Z', end: '2026-11-21T16:30:00Z', timezone: 'UTC', location: 'Library room 4', attendees: ['priya.nair@example.com', 'sam.o@example.com'], description: 'Problem set 7, sections 3 to 5.' }, command: '{"summary":"Analysis study group","start":"2026-11-21T15:00:00Z","end":"2026-11-21T16:30:00Z","attendees":["priya.nair@example.com","sam.o@example.com"],"location":"Library room 4","description":"Problem set 7, sections 3 to 5."}' },
        email: { tool: 'google_send_mail', reason: 'This sends an email as you to someone outside your devices.', preview: { kind: 'email', account: 'student@example.com', to: ['prof.lee@example.edu'], cc: ['ta@example.edu'], subject: 'Extension request for Problem Set 7', body: 'Dear Professor Lee,\n\nI am writing to ask for a two-day extension on Problem Set 7 because of a lab conflict.\n\nThank you,\nAlex', attachments: ['pset7_draft.pdf'] }, command: '{"to":["prof.lee@example.edu"],"cc":["ta@example.edu"],"subject":"Extension request for Problem Set 7","body":"Dear Professor Lee, ...","attachments":["pset7_draft.pdf"]}' },
        doc: { tool: 'google_append_doc', reason: 'This adds text to a document in your Google Drive.', preview: { kind: 'doc', account: 'student@example.com', title: 'Study notes', mode: 'append', body: 'Week 11: compactness implies sequential compactness in metric spaces. Revisit Heine-Borel proof.' }, command: '{"document":"Study notes","mode":"append","text":"Week 11: compactness implies ..."}' },
        long_email: { tool: 'google_send_mail', reason: 'This sends an email as you to someone outside your devices.', preview: { kind: 'email', account: 'student@example.com', to: ['team@example.org'], subject: 'Thursday agenda', body }, command: JSON.stringify({ to: ['team@example.org'], subject: 'Thursday agenda', body }) },
        json_command: { tool: 'google_create_event', reason: 'This adds an event to your calendar.', command: 'google_create_event {"summary":"Dentist","start":"2026-11-24T09:00:00-05:00","end":"2026-11-24T09:45:00-05:00"}' },
      }
      ctx.broadcast({ ...base, ...(msgs[kind] || msgs.calendar) })
      return json(200, { ok: true, id }), true
    }

    const m = p.match(/^\/api\/connectors(?:\/([^/]+))?(?:\/(connect\/start|connect\/finish|disconnect|test))?$/)
    if (!m) return false
    if (missing) return json(404, { error: 'not found' }), true
    const [, id, action] = m
    const snapshot = () => ({ connectors_enabled: true, local_only: localOnly, connectors: empty ? [] : conns.map(view), rejected_tools: [] })
    if (!id && req.method === 'GET') return json(200, snapshot()), true
    if (!id && req.method === 'PATCH') {
      readBody((b) => {
        if (!Object.keys(b).length || Object.values(b).some((v) => typeof v !== 'boolean')) return json(422, { error: 'body must be {"enabled": bool} and/or {"local_only": bool}' })
        if (typeof b.local_only === 'boolean') localOnly = b.local_only
        return json(200, snapshot())
      })
      return true
    }
    if (id === 'audit' && req.method === 'GET') return json(200, { entries: audit.slice(0, Number(url.searchParams.get('limit') || 50)) }), true
    const c = find(id)
    if (!c) return json(404, { error: `unknown connector ${id}` }), true

    readBody((b) => {
      if (req.method === 'PATCH' && !action) {
        if (typeof b.enabled === 'boolean') { c.enabled = b.enabled; c.state = b.enabled ? (c.account ? 'healthy' : 'disconnected') : 'disabled' }
        for (const [name, v] of Object.entries(b.capabilities || {})) {
          const cap = c.capabilities.find((x) => x.name === name)
          if (!cap) return json(422, { error: `unknown capability ${name}` })
          if (typeof v.read === 'boolean') cap.read = v.read
          if (typeof v.write === 'boolean') {
            if (v.write && !cap.write_granted) return json(409, { error: { code: 'consent_required', message: 'Write access needs a new consent' } })
            cap.write = v.write
          }
        }
        for (const [name, risk] of Object.entries(b.tools || {})) {
          const t = c.tools.find((x) => x.name === name)
          if (!t || !RISK.includes(risk)) return json(422, { error: `bad tool or policy ${name}` })
          if (RISK.indexOf(risk) < RISK.indexOf(t.risk)) return json(422, { error: 'A policy can only be made stricter here' })
          t.risk = risk
        }
        return json(200, view(c))
      }
      if (req.method === 'POST' && action === 'test') {
        if (c.state === 'needs_reconnect') return json(200, { ok: false, detail: 'Google rejected the saved sign-in. Reconnect to fix it.' })
        if (c.state === 'disconnected') return json(200, { ok: false, detail: 'Not connected.' })
        return json(200, { ok: true, detail: `Reached ${c.name} in 212 ms.` })
      }
      if (req.method === 'POST' && action === 'disconnect') {
        c.state = 'disconnected'; c.account = ''; c.last_error = ''; c.fix_hint = ''
        for (const x of c.capabilities) x.write = x.write_granted = false
        log(c, 'disconnect', 'write', 'allow')
        return json(200, view(c))
      }
      if (req.method === 'POST' && action === 'connect/start') {
        if (localOnly && cloud(c)) return json(409, { error: 'Local-only mode is on: cloud connectors are paused.' })
        if (cloud(c) && b.acknowledged_egress !== true) return json(422, { error: 'acknowledge the data-egress disclosure first', needs: 'acknowledged_egress' })
        const cfg = flows[c.id] || { flow: c.auth === 'oauth_device' ? 'device' : c.auth === 'api_key' ? 'api_key' : 'loopback', outcome: 'ok', expires: 900 }
        const state = ctx.uid('st')
        sessions.set(state, { id: c.id, write: Boolean(b.write), polls: 0, ...cfg })
        if (cfg.flow === 'device') return json(200, { flow: 'device', state, user_code: 'WDJB-MJHT', url: 'https://microsoft.com/devicelogin', message: `Open the link, sign in to ${c.name} and enter this code.`, expires_in: cfg.expires, interval: 1 })
        if (cfg.flow === 'paste_url') return json(200, { flow: 'paste_url', state, url: `https://accounts.example.com/o/oauth2/auth?state=${state}`, expires_in: cfg.expires })
        if (cfg.flow === 'api_key') return json(200, { flow: 'api_key', state })
        return json(200, { flow: 'loopback', state, url: `https://accounts.example.com/o/oauth2/auth?state=${state}`, message: 'Your browser opens the sign-in page. Approve the access there.', expires_in: cfg.expires, interval: 1 })
      }
      if (req.method === 'POST' && action === 'connect/finish') {
        const s = sessions.get(b.state)
        if (!s || s.id !== c.id) return json(400, { connected: false, pending: false, error: 'That sign-in attempt is unknown or its state does not match.' })
        s.polls += 1
        if (s.flow === 'paste_url') {
          if (!String(b.redirect_url || '').includes(b.state)) return json(400, { connected: false, pending: false, error: 'The state in that address does not match this sign-in.' })
        } else if (s.flow === 'api_key') {
          if (!b.api_key) return json(400, { connected: false, pending: false, error: 'A key is required.' })
        } else if (s.polls < 2) return json(202, { connected: false, pending: true, error: 'authorization pending' })
        if (s.outcome !== 'ok') { sessions.delete(b.state); return json(400, { connected: false, pending: false, error: OUTCOME_TEXT[s.outcome] || s.outcome }) }
        sessions.delete(b.state)
        c.state = 'healthy'; c.last_error = ''; c.fix_hint = ''; c.last_ok = ago(1)
        c.account = c.account || (c.id === 'microsoft' ? 'student@uni.example.edu' : 'student@example.com')
        for (const x of c.capabilities) if (s.write && x.write_scopes.length) x.write_granted = true
        log(c, 'connect', 'read', 'allow')
        return json(200, view(c))
      }
      return json(405, { error: 'method not allowed' })
    })
    return true
  }
  handle.reset = reset
  return handle
}
