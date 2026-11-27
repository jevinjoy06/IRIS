// iris:// deep links. They can be triggered by any web page, so they are limited to focusing the
// window; nothing privileged is reachable from a URL.
const ACTIONS = ['open', 'command', 'ambient']

function parseDeepLink(url) {
  try {
    const u = new URL(url)
    if (u.protocol !== 'iris:') return null
    const action = (u.hostname || u.pathname.replace(/^\/+/, '')).toLowerCase()
    return ACTIONS.includes(action) ? action : null
  } catch {
    return null
  }
}

module.exports = { parseDeepLink, ACTIONS }
