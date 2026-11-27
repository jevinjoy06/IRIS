// One place that decides what the header says about the hub link, and which side is at fault.
//   conn = { wsOpen, wsAuthFailed, poll: null | { ok: true } | { ok: false, kind, message }, tokenError, online }
// Returns { level: 'connected'|'reconnecting'|'offline'|'auth', side: 'none'|'hub'|'dashboard'|'link', headline, detail }
export function describeConnection(conn, hubHttp) {
  const { wsOpen = false, wsAuthFailed = false, poll = null, tokenError = null, online = true } = conn || {}
  const at = hubHttp || 'the hub'
  if (online === false) {
    return { level: 'offline', side: 'dashboard', headline: 'this computer is offline', detail: `The dashboard has no network; the hub at ${at} may be fine.` }
  }
  if (wsAuthFailed || (poll && !poll.ok && poll.kind === 'unauthorized')) {
    return {
      level: 'auth',
      side: 'dashboard',
      headline: `hub at ${at} refused the dashboard's credentials`,
      detail: tokenError ? `The dashboard could not get one: ${tokenError}` : 'Hub is up; set hub_token in config.json or pair this app.',
    }
  }
  if (poll && !poll.ok && poll.kind === 'unreachable') {
    if (wsOpen) {
      return { level: 'reconnecting', side: 'hub', headline: `hub unreachable at ${at} (status requests)`, detail: `Live chat link is still open but status polling fails: ${poll.message}.` }
    }
    return { level: 'offline', side: 'hub', headline: `hub unreachable at ${at}`, detail: `The hub is down or its address is wrong; the dashboard itself is running. ${poll.message}.` }
  }
  if (poll && !poll.ok) {
    return { level: 'reconnecting', side: 'hub', headline: `hub at ${at} is up but erroring`, detail: poll.message }
  }
  if (!wsOpen) {
    if (poll && poll.ok) {
      return { level: 'reconnecting', side: 'link', headline: `hub at ${at} is up; live link reconnecting`, detail: 'Status polling works; only the WebSocket to the hub is down.' }
    }
    return { level: 'reconnecting', side: 'none', headline: `connecting to the hub at ${at}`, detail: '' }
  }
  return { level: 'connected', side: 'none', headline: 'connected', detail: '' }
}

// Reconnect delay: 1s, 2s, 4s ... capped at 15s (the old fixed 3s hammered a down hub forever).
export function nextBackoff(attempt) {
  return Math.min(15000, 1000 * 2 ** Math.max(0, Math.min(attempt, 10)))
}
