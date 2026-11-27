// Runtime config. In Electron the preload exposes window.irisConfig (read from
// config.json). In a plain browser (dev, Playwright) fall back to URL params
// (?hub=ws://host:7865/ws&token=...) and then to localhost.
const params = new URLSearchParams(typeof location !== 'undefined' ? location.search : '')
const injected = typeof window !== 'undefined' ? window.irisConfig : undefined

// Browser-mode token handoff: read once, then scrub it from the address bar
// and history so it doesn't linger in the URL.
if (params.has('token') && typeof history !== 'undefined') {
  const clean = new URL(location.href)
  clean.searchParams.delete('token')
  history.replaceState(null, '', clean.toString())
}

// When the page is served BY the hub (the installed/browser build at <hub>/app/), the hub is the page's own origin:
// same host:port, ws/wss by page scheme. Anywhere else (Electron, Vite dev, a file) the default stays localhost.
export function servingOriginHub(loc) {
  try {
    if (!loc || !/^https?:$/.test(loc.protocol) || !/^\/app(\/|$)/.test(loc.pathname || '')) return null
    return `${loc.protocol === 'https:' ? 'wss' : 'ws'}://${loc.host}/ws`
  } catch {
    return null
  }
}

export const config = {
  hubUrl: injected?.hubUrl || params.get('hub') || servingOriginHub(typeof location !== 'undefined' ? location : null) || 'ws://localhost:7865/ws',
  // R3-09 endpoint ladder: optional; absent = legacy single hubUrl, no probing.
  hubUrls: Array.isArray(injected?.hubUrls) && injected.hubUrls.length ? injected.hubUrls : null,
  hubId: injected?.hubId || null,
  allowLan: Boolean(injected?.allowLan),
  lanSubnets: injected?.lanSubnets || [],
  isHub: injected?.role === 'hub',
  hubToken: params.get('token') || '', // browser-dev only; Electron never exposes the token to the page
  auth: injected?.auth || 'token', // 'oauth': pair via the device-code flow (main process holds the refresh token)
  hostname: injected?.hostname || 'browser-dev',
  deviceName: injected?.deviceName || null,
}

// ws://host:port/ws -> http://host:port ; wss -> https
export function httpBase(wsUrl = config.hubUrl) {
  try {
    const u = new URL(wsUrl)
    u.protocol = u.protocol === 'wss:' ? 'https:' : 'http:'
    u.pathname = ''
    u.search = ''
    u.hash = ''
    return u.toString().replace(/\/$/, '')
  } catch {
    return 'http://localhost:7865'
  }
}

export const isElectron = Boolean(typeof window !== 'undefined' && window.irisWindow)
