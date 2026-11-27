// "Create diagnostics file": ask the hub for the scrubbed zip and hand back a Blob. Deps are injected so node can test it.
// Plain-language errors only: no status numbers, paths or addresses.
export const DIAG_PATH = '/api/log/diagnostics'

export async function requestDiagnostics({ fetchFn = globalThis.fetch, base, headers = {}, clientLog = '', timeoutMs = 60000 }) {
  const ctl = new AbortController()
  const t = setTimeout(() => ctl.abort(), timeoutMs)
  try {
    const res = await fetchFn(base + DIAG_PATH, {
      method: 'POST',
      headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_log: clientLog.slice(-400000) }),
      signal: ctl.signal,
    })
    if (res.status === 401 || res.status === 403) return { ok: false, error: 'This device is not allowed to make a diagnostics file. Ask the person who runs the hub, or make it on the hub computer.' }
    if (res.status === 404) return { ok: false, error: 'This hub is too old to make a diagnostics file. Update it first.' }
    if (!res.ok) return { ok: false, error: 'The hub could not make the file. Try again in a moment.' }
    const blob = await res.blob()
    const cd = res.headers?.get?.('content-disposition') || ''
    const name = /filename="?([\w.-]+)"?/.exec(cd)?.[1] || 'iris-diagnostics.zip'
    return { ok: true, blob, filename: name }
  } catch (err) {
    if (err?.name === 'AbortError') return { ok: false, error: 'The hub took too long. Try again in a moment.' }
    return { ok: false, error: 'IRIS could not reach the hub, so it cannot make the file. Check that the hub is running.' }
  } finally {
    clearTimeout(t)
  }
}

// Hand a Blob to the user as a download.
export function saveBlob(blob, filename) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 5000)
}
