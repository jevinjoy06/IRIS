// Settings -> Access: one combined line for "how this device signs in" AND "can it reach the hub right now".
// Pure (no React, no network): unit-tested in test/access_state.test.mjs.

// ws://100.64.0.5:7865/ws -> { host, port, hostPort, defaulted }. A URL without a port gets the scheme default,
// and says so, because "the hub is on :7865" is the usual cause of a hub that "does not answer".
export function hubHostPort(hubUrl) {
  try {
    const u = new URL(hubUrl)
    const secure = u.protocol === 'wss:' || u.protocol === 'https:'
    const port = u.port || (secure ? '443' : '80')
    const host = u.hostname.includes(':') ? `[${u.hostname.replace(/^\[|\]$/g, '')}]` : u.hostname
    return { host, port, hostPort: `${host}:${port}`, defaulted: !u.port }
  } catch {
    return null
  }
}

const SIGN_IN = (auth, hasToken) => (auth === 'oauth' ? 'Paired (OAuth)' : hasToken ? 'Shared token' : 'Not set (loopback dev only)')

// -> { tone: 'ok'|'warn'|'fail', label, detail, checks: string[], retry: boolean }
export function accessView({ auth, hasToken, connected, hubUrl, isHub = false, authIssue = null }) {
  const how = SIGN_IN(auth, hasToken)
  // SA2-03: the hub refused the address this device dials it by (421). Say so plainly, even if a socket is open: the credential is fine.
  if (authIssue && authIssue.code === 'host_not_allowed') {
    const hp0 = hubHostPort(hubUrl)
    const where0 = hp0 ? hp0.hostPort : 'this address'
    return {
      tone: 'fail',
      label: `The hub doesn't recognise the address ${where0}`,
      detail: `${authIssue.message || `Add ${where0} to IRIS_ALLOWED_HOSTS on the hub, or use its IP address or Tailscale name.`} This device stays paired: it reconnects by itself once the hub knows the name.`,
      checks: [`On the hub, add ${hp0 ? hp0.host : 'the name'} to IRIS_ALLOWED_HOSTS (comma separated) and restart it, or change this device's hub address to the hub's IP address or Tailscale name.`],
      retry: true,
    }
  }
  const signedIn = auth === 'oauth' || Boolean(hasToken)
  const hp = hubHostPort(hubUrl)
  if (connected) return { tone: signedIn ? 'ok' : 'warn', label: how, detail: '', checks: [], retry: false }
  const where = hp ? hp.hostPort : 'the saved address'
  const checks = [
    isHub ? 'IRIS hub is running on this PC (Settings > Health, or start it from the tray icon).' : 'The hub is running on your desktop and the desktop is awake.',
    ...(isHub ? [] : ['Tailscale is on, on both this device and the desktop.']),
    `The hub's port${hp ? ` (${hp.port})` : ''} is allowed through the desktop's firewall.`,
  ]
  if (hp && hp.defaulted) checks.push(`The saved address has no port, so ${hp.port} is used. The hub normally listens on 7865.`)
  return {
    tone: 'fail',
    label: signedIn ? `${how}, but your hub is not reachable at ${where}` : `Not connected: your hub is not reachable at ${where}`,
    detail: signedIn ? 'This device is still paired; nothing needs to be re-paired unless the hub says it no longer knows this device.' : '',
    checks,
    retry: true,
  }
}
