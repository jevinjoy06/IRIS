// R4-03b: the app supervises this machine's helpers (the device agent and the voice pipeline).
//
// Credentials: the hub redeems ONE pairing code into three grants (app, agent, voice). Electron main never keeps the
// helper tokens: `start` receives them once, writes that helper's credential as a single JSON line to ITS stdin, and
// closes the pipe. The helper stores and rotates the token itself (oauth_client.CredentialStore). The token is never in
// argv, never in the environment, never logged. Restarts after the first successful start launch the helper WITHOUT a
// token: it reads its own store.
//
// Supervision: restart with backoff (1 s doubling to 60 s); five failures inside ten minutes = give up and report
// `stopped` with a plain reason. States reported to the renderer (and the hub's `devices` topic):
//   starting | ready | stopped | not_installed
const { spawn: nodeSpawn } = require('child_process')

const BACKOFF_START_MS = 1000
const BACKOFF_MAX_MS = 60000
const GIVE_UP_AFTER = 5
const GIVE_UP_WINDOW_MS = 10 * 60 * 1000
const READY_AFTER_MS = 5000 // a helper that stays up this long is "ready" and its one-time credential is dropped

// the fields a helper may receive on stdin; anything else is dropped before it is written
const CREDENTIAL_FIELDS = ['refresh_token', 'grant_id', 'proof_key', 'hub_id', 'hub_key']

function cleanCredential(raw) {
  if (!raw || typeof raw !== 'object' || typeof raw.refresh_token !== 'string' || !raw.refresh_token) return null
  const out = {}
  for (const k of CREDENTIAL_FIELDS) if (typeof raw[k] === 'string' && raw[k].length <= 4096) out[k] = raw[k]
  return out
}

// An environment for the child without anything secret-shaped from ours.
function childEnv(env, extra = {}) {
  const out = {}
  for (const [k, v] of Object.entries(env || {})) if (!/token|secret|password|credential|api_?key/i.test(k)) out[k] = v
  return { ...out, PYTHONUTF8: '1', ...extra }
}

function createCompanions({ spawn = nodeSpawn, setTimer = setTimeout, clearTimer = clearTimeout, now = Date.now, onState = () => {}, env = process.env } = {}) {
  const items = new Map()

  function report(name) {
    const it = items.get(name)
    if (it) onState({ name, state: it.state, reason: it.reason || null })
  }
  function setState(it, state, reason = null) {
    it.state = state
    it.reason = reason
    report(it.name)
  }

  function launch(it) {
    const withToken = it.credential != null
    let child
    try {
      child = spawn(it.spec.command, [...it.spec.args, ...(withToken ? ['--token-stdin'] : [])], {
        cwd: it.spec.cwd, env: childEnv(env, it.spec.env), stdio: ['pipe', 'ignore', 'ignore'], windowsHide: true,
      })
    } catch (err) {
      return failed(it, `could not start: ${String(err && err.message ? err.message : err).slice(0, 120)}`)
    }
    it.child = child
    it.startedAt = now()
    setState(it, 'starting')
    if (withToken && child.stdin) {
      // one line, then close the pipe: the helper must read it before anything else
      child.stdin.on('error', () => {})
      child.stdin.end(`${JSON.stringify(it.credential)}\n`)
    }
    it.readyTimer = setTimer(() => {
      if (it.child === child) {
        it.credential = null // the helper has been up long enough to have stored it: forget it
        it.streak = 0
        it.backoff = BACKOFF_START_MS
        setState(it, 'ready')
      }
    }, READY_AFTER_MS)
    child.on('error', (err) => it.child === child && exited(it, child, `could not run: ${String(err && err.message ? err.message : err).slice(0, 120)}`))
    child.on('exit', (code) => it.child === child && exited(it, child, `exited with code ${code}`))
  }

  function exited(it, child, why) {
    clearTimer(it.readyTimer)
    it.child = null
    if (it.wantStopped) return setState(it, 'stopped', 'stopped')
    failed(it, why)
  }

  function failed(it, why) {
    const t = now()
    it.failures = it.failures.filter((x) => t - x < GIVE_UP_WINDOW_MS).concat(t)
    if (it.failures.length >= GIVE_UP_AFTER) {
      it.credential = null
      return setState(it, 'stopped', `${it.label} stopped: it keeps failing (${why})`)
    }
    const wait = it.backoff
    it.backoff = Math.min(BACKOFF_MAX_MS, it.backoff * 2)
    setState(it, 'starting', `restarting in ${Math.round(wait / 1000)} s (${why})`)
    it.restartTimer = setTimer(() => launch(it), wait)
  }

  return {
    // spec: { command, args, cwd, env?, label, available? }; credential: the helper's own grant, or null (it has one stored)
    start(name, spec, credential = null) {
      this.stop(name)
      const it = { name, spec, label: spec.label || name, credential: cleanCredential(credential), failures: [], backoff: BACKOFF_START_MS, state: 'starting', child: null, wantStopped: false }
      items.set(name, it)
      if (spec.available === false) {
        it.credential = null
        setState(it, 'not_installed', `${it.label} is not installed on this PC`)
        return it
      }
      launch(it)
      return it
    },
    stop(name) {
      const it = items.get(name)
      if (!it) return
      it.wantStopped = true
      clearTimer(it.readyTimer)
      clearTimer(it.restartTimer)
      it.credential = null
      if (it.child) {
        try { it.child.kill() } catch { /* already gone */ }
        it.child = null
      }
      setState(it, 'stopped', 'stopped')
      items.delete(name)
    },
    stopAll() {
      for (const name of [...items.keys()]) this.stop(name)
    },
    states() {
      return Object.fromEntries([...items.entries()].map(([n, it]) => [n, { state: it.state, reason: it.reason || null }]))
    },
    // test hook: does a helper still hold a one-time credential in memory?
    holdsCredential(name) {
      const it = items.get(name)
      return Boolean(it && it.credential)
    },
  }
}

module.exports = { createCompanions, cleanCredential, childEnv, BACKOFF_START_MS, BACKOFF_MAX_MS, GIVE_UP_AFTER, READY_AFTER_MS }
