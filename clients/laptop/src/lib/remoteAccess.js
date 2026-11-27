// R4-01c: pure view logic for the "Let my other devices reach IRIS" switch in Devices & access.
// Input is GET /api/setup/remote_access (only answered on the hub PC itself; elsewhere the panel stays hidden).
export function remoteAccessView(ra) {
  if (!ra || typeof ra !== 'object') return null
  if (ra.host_override) {
    return { state: 'override', canToggle: false, on: false, text: 'This PC was set up by hand to listen on a specific address, so this switch is off. Remove that setting to use it.', restart: null }
  }
  const restart = ra.restart_needed ? (ra.auto_restart ? 'IRIS restarts by itself in a few seconds to apply this.' : 'Restart IRIS from the icon near the clock (Restart hub) to apply this.') : null
  if (ra.tailscale === 'missing') {
    return { state: 'missing', canToggle: false, on: false, button: 'Get Tailscale', text: 'Your devices talk to each other over Tailscale, a free private network. Nothing goes through the internet in the open.', restart }
  }
  if (ra.tailscale === 'signed_out') {
    return { state: 'signed_out', canToggle: false, on: ra.mode === 'tailscale', text: 'Sign in to Tailscale from its icon near the clock. IRIS picks it up by itself.', restart }
  }
  const name = typeof ra.display_name === 'string' ? ra.display_name.slice(0, 40) : 'IRIS'
  return { state: 'connected', canToggle: true, on: ra.mode === 'tailscale', text: ra.mode === 'tailscale' ? `Your other devices will find this PC as ${name}.` : 'Off: only this PC can reach IRIS.', restart }
}
