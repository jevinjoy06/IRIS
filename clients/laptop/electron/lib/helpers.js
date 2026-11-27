// R4-03c: after the app pairs (one code, one device group) it starts this PC's two helpers with their OWN grants.
//
// `grants` is the `also` map the hub returned: { 'iris-agent': {refresh_token, ...}, 'iris-voice': {...} }. Each grant is
// written once to its helper's stdin by lib/companions.js (never argv, never the environment, never a file written by
// the app, never logged). A helper that is not installed on this PC is reported as such, not started.
'use strict'

const path = require('path')
const fs = require('fs')

const HELPER_IDS = { 'iris-agent': 'agent', 'iris-voice': 'voice' }
const WANT_HELPERS = Object.keys(HELPER_IDS)

// Only a ws/wss address of the hub the app just paired with is ever passed to a helper (it is not secret).
function safeHubUrl(url) {
  try {
    const u = new URL(String(url))
    return u.protocol === 'ws:' || u.protocol === 'wss:' ? `${u.protocol}//${u.host}${u.pathname === '/' ? '/ws' : u.pathname}` : null
  } catch {
    return null
  }
}

// What to run for each helper. Fixed argv (no shell); the only variable parts are the interpreter we found and the hub URL.
function helperSpecs({ P, python, hubUrl, exists = fs.existsSync }) {
  const url = safeHubUrl(hubUrl)
  const root = P.hubBundle
  const agentDir = path.join(root, 'clients', 'laptop')
  const agentPy = path.join(agentDir, 'agent.py')
  const voiceMain = path.join(root, 'voice', '__main__.py')
  return {
    agent: { command: python, args: [agentPy, ...(url ? ['--hub-url', url] : [])], cwd: agentDir, label: 'Actions on this laptop', available: Boolean(python && url && exists(agentPy)) },
    voice: { command: python, args: ['-m', 'voice', ...(url ? ['--hub-url', url] : [])], cwd: root, label: 'Voice', available: Boolean(python && url && exists(voiceMain)) },
  }
}

// Start every helper the hub gave a grant for. Returns the names started (or reported not_installed).
function startHelpers({ companions, grants, specs, hubId = null, hubKey = null }) {
  const started = []
  for (const [clientId, name] of Object.entries(HELPER_IDS)) {
    const g = grants && grants[clientId]
    if (!g || typeof g.refresh_token !== 'string' || !g.refresh_token) continue
    companions.start(name, specs[name], { ...g, ...(hubId ? { hub_id: hubId } : {}), ...(hubKey ? { hub_key: hubKey } : {}) })
    started.push(name)
  }
  return started
}

module.exports = { helperSpecs, startHelpers, safeHubUrl, WANT_HELPERS, HELPER_IDS }
