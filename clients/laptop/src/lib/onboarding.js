// First-run checklist, driven by the hub's /api/doctor report (hub/doctor.py to_json: { summary, checks: [{name,status,detail,hint}] }),
// /api/google/status and the live device list. Pure so node can test it.

const OK = new Set(['PASS', 'INFO'])
const byName = (checks, re) => (Array.isArray(checks) ? checks : []).filter((c) => c && typeof c.name === 'string' && re.test(c.name))

function worst(list) {
  return list.find((c) => c.status === 'FAIL') || list.find((c) => c.status === 'WARN') || null
}

export const TRY_PROMPTS = ['What is on my calendar today?', 'Summarise my unread email', 'How much disk space is free on this machine?']

// Returns the ordered checklist. `doctor`/`google` may be null (endpoint missing or still loading):
// the item then falls back to what the live data says, or stays "not done" with a plain hint.
export function buildChecklist({ doctor, google, devices, connected, hasSpoken = false }) {
  const checks = doctor && Array.isArray(doctor.checks) ? doctor.checks : null
  const execDevices = (devices || []).filter((d) => d && d.can_execute).length

  const voiceBad = checks ? worst(byName(checks, /^(Voice|Wake word)/i)) : null
  const googleCheck = checks ? byName(checks, /^Google$/i)[0] : null
  const googleDone = google ? Boolean(google.authorized) : googleCheck ? OK.has(googleCheck.status) && !/not (set up|configured|connected)/i.test(googleCheck.detail || '') : false

  return [
    {
      id: 'laptop',
      title: 'Connect another device',
      body: execDevices >= 2 ? `${execDevices} devices can run commands.` : 'IRIS can act on every machine you pair, not just this one. Approve a device under Settings, Devices & access.',
      done: execDevices >= 2,
      action: { id: 'goto', label: 'Pair a device', view: 'settings', scrollTo: 'Devices & access' },
    },
    {
      id: 'voice',
      title: 'Turn on voice',
      body: !checks ? 'Say “hey iris” to talk. Needs the voice models installed on the hub.' : voiceBad ? `${voiceBad.detail || 'Voice is not ready.'}` : 'Say “hey iris” to talk to IRIS.',
      done: Boolean(checks) && !voiceBad,
      hint: voiceBad?.hint || '',
    },
    {
      id: 'google',
      title: 'Connect Google',
      body: googleDone ? 'Calendar and email are available.' : 'Lets IRIS read your calendar and email. Optional.',
      done: googleDone,
      hint: googleDone ? '' : 'python scripts/google_auth.py', // advanced only: shown behind "Show the command"
      action: googleDone ? undefined : { id: 'goto', label: 'Connect Google: open Connections', view: 'connections' },
    },
    {
      id: 'try',
      title: 'Try it',
      body: TRY_PROMPTS[0],
      done: hasSpoken,
      action: { id: 'send', label: 'Ask now', text: TRY_PROMPTS[0], disabled: !connected },
    },
  ]
}

export const pendingCount = (items) => items.filter((i) => !i.done).length
