// Client/hub version compatibility. Mirrors hub/version.py check_compat.
const MIN_HUB_VERSION = '1.0.0'
const PROTOCOL = 1

function parse(v) {
  const m = /^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?/.exec(String(v || ''))
  return m ? [m[1], m[2] || 0, m[3] || 0].map(Number) : [0, 0, 0]
}
const cmp = (a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]

function checkCompat(clientVersion, status) {
  if (!status || !status.version) {
    return { ok: true, level: 'warn', message: 'Hub does not report a version (older hub?); update it to match this app.' }
  }
  if (status.protocol !== undefined && status.protocol !== PROTOCOL) {
    return { ok: false, level: 'error', message: `Protocol mismatch (app ${PROTOCOL}, hub ${status.protocol}). Update the older side.` }
  }
  const c = parse(clientVersion)
  if (status.min_client_version && cmp(c, parse(status.min_client_version)) < 0) {
    return { ok: false, level: 'error', message: `This app (${clientVersion}) is older than the hub requires (${status.min_client_version}). Update the app.` }
  }
  const h = parse(status.version)
  if (cmp(h, parse(MIN_HUB_VERSION)) < 0) return { ok: false, level: 'error', message: `Hub ${status.version} is too old for this app.` }
  if (c[0] !== h[0]) return { ok: false, level: 'error', message: `Major version differs (app ${clientVersion}, hub ${status.version}).` }
  if (c[1] !== h[1]) return { ok: true, level: 'warn', message: `App ${clientVersion} and hub ${status.version} differ; update to match.` }
  return { ok: true, level: 'ok', message: 'Versions compatible.' }
}

function statusUrl(wsUrl) {
  const u = new URL(wsUrl)
  u.protocol = u.protocol === 'wss:' ? 'https:' : 'http:'
  u.pathname = '/status'
  u.search = ''
  return u.toString()
}

async function fetchCompat(clientVersion, hubUrl, fetchImpl = fetch, timeoutMs = 4000) {
  try {
    const res = await fetchImpl(statusUrl(hubUrl), { signal: AbortSignal.timeout(timeoutMs) })
    if (!res.ok) return { ok: true, level: 'warn', message: `Hub /status returned ${res.status}` }
    return checkCompat(clientVersion, await res.json())
  } catch (err) {
    return { ok: true, level: 'unknown', message: `Hub unreachable: ${err.message}` }
  }
}

module.exports = { checkCompat, fetchCompat, statusUrl, parse, PROTOCOL }
