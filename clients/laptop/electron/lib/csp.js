// Page CSP (one source of truth for index.html, the Vite dev server and the production build) and runtime narrowing.
//
// Production page policy: no 'unsafe-inline' and no eval anywhere. Why no style-src-attr: React (and the code in src/) sets
// inline styles through the CSSOM (element.style.x = ..., style.setProperty), which CSP never blocks; only a style="..."
// attribute in parsed markup, a <style> element or setAttribute('style') is blocked, and the renderer has none of those
// (Tailwind is a built stylesheet; test/csp.test.mjs scans src/ and index.html for them). Development (Vite) needs
// 'unsafe-inline' for the React refresh preamble (an inline module script) and for the <style> tags HMR injects, so only
// the dev server gets it. connect-src stays scheme-wide here because the hub URL is user config; the runtime header
// below (added by the main process, intersected with this one) pins it to the configured hub origin.
//
// Runtime CSP narrowing. The static <meta> CSP in index.html has to allow any hub (the URL is user config),
// so the main process adds a second Content-Security-Policy header limited to the configured hub origin.
// Browsers enforce every policy they are given, so the effective connect-src is the intersection: a script
// running in the page can only talk to the hub (and the page itself), not post data to arbitrary hosts.

const PAGE_BASE = [
  ["default-src", "'self'"],
  ["script-src", "'self'"],
  ["style-src", "'self'"],
  ["connect-src", 'ws: wss: http: https:'],
  ["font-src", "'self' data:"],
  ["img-src", "'self' data:"],
  ["media-src", 'blob:'],
  ["frame-src", "'none'"],
  ["worker-src", "'self'"],
  ["object-src", "'none'"],
  ["base-uri", "'none'"],
  ["form-action", "'none'"],
]

// `dev: true` (Vite dev server only) relaxes script-src and style-src with 'unsafe-inline'; nothing else differs.
function buildPageCsp({ dev = false } = {}) {
  return PAGE_BASE.map(([name, value]) => {
    const relax = dev && (name === 'script-src' || name === 'style-src')
    return `${name} ${value}${relax ? " 'unsafe-inline'" : ''}`
  }).join('; ') + ';'
}

function hubOrigins(hubUrl) {
  try {
    const u = new URL(hubUrl)
    if (!/^(ws|wss|http|https)$/.test(u.protocol.replace(':', ''))) return null
    const secure = u.protocol === 'wss:' || u.protocol === 'https:'
    const host = u.host
    return secure ? [`wss://${host}`, `https://${host}`] : [`ws://${host}`, `http://${host}`]
  } catch {
    return null
  }
}

// Returns the policy string, or null when the hub URL is unusable (caller then keeps only the meta CSP).
function buildHubCsp(hubUrl, { frameAncestors = false } = {}) {
  const origins = hubOrigins(hubUrl)
  if (!origins) return null
  return [
    `connect-src 'self' ${origins.join(' ')}`,
    "object-src 'none'",
    "base-uri 'none'",
    "frame-src 'none'",
    "form-action 'none'",
    ...(frameAncestors ? ["frame-ancestors 'none'"] : []),
  ].join('; ')
}

// Adds the narrowing header to every response the app's window receives (file:// and the dev server).
function applyHubCsp(session, hubUrl) {
  const csp = buildHubCsp(hubUrl)
  if (!csp) return false
  // frame-ancestors only on top-level documents: sent on a subFrame response (a live embed) it would forbid the embed itself.
  const topCsp = buildHubCsp(hubUrl, { frameAncestors: true })
  session.webRequest.onHeadersReceived((details, callback) => {
    const headers = { ...(details.responseHeaders || {}) }
    const key = Object.keys(headers).find((k) => k.toLowerCase() === 'content-security-policy')
    headers[key || 'Content-Security-Policy'] = [...(key ? headers[key] : []), details.resourceType === 'mainFrame' ? topCsp : csp]
    callback({ responseHeaders: headers })
  })
  return true
}

module.exports = { buildPageCsp, buildHubCsp, hubOrigins, applyHubCsp }
