// Fetch wrapper that says WHY a hub call failed, so the UI can tell "hub down" from "credentials refused" from
// "hub answered with junk". fetchImpl is injectable for tests.
export class HubError extends Error {
  constructor(kind, message, status = 0) {
    super(message)
    this.name = 'HubError'
    this.kind = kind // 'unreachable' | 'unauthorized' | 'http' | 'badbody'
    this.status = status
  }
}

export async function hubJson(base, path, { token = '', method = 'GET', timeoutMs = 8000, fetchImpl = globalThis.fetch } = {}) {
  const ctl = new AbortController()
  const timer = setTimeout(() => ctl.abort(), timeoutMs)
  let res
  try {
    res = await fetchImpl(`${base}${path}`, {
      method,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal: ctl.signal,
    })
  } catch (err) {
    const why = ctl.signal.aborted ? `no answer within ${Math.round(timeoutMs / 1000)}s` : String((err && err.message) || err)
    throw new HubError('unreachable', why)
  } finally {
    clearTimeout(timer)
  }
  if (res.status === 401 || res.status === 403) throw new HubError('unauthorized', `hub refused the credentials (${res.status})`, res.status)
  if (!res.ok) throw new HubError('http', `hub answered ${res.status}`, res.status)
  try {
    return await res.json()
  } catch {
    throw new HubError('badbody', 'hub answered with something that is not JSON', res.status)
  }
}
