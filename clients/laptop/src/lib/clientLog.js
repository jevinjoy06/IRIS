// A small in-memory log of this app's own problems (uncaught errors, failed promises, console warnings/errors).
// "Create diagnostics file" sends its tail to the hub, which scrubs it like the hub log before it goes in the zip.
// Nothing is written to disk and nothing leaves the device unless the owner makes a diagnostics file.
const MAX = 300
const MAX_LINE = 400

const lines = []

function safeJson(v) {
  try {
    return JSON.stringify(v) ?? String(v)
  } catch {
    return String(v)
  }
}

export function record(level, ...parts) {
  const text = parts
    .map((p) => (p instanceof Error ? `${p.name}: ${p.message}` : typeof p === 'string' ? p : safeJson(p)))
    .join(' ')
    .replace(/\s+/g, ' ')
    .slice(0, MAX_LINE)
  lines.push(`${new Date().toISOString()} ${level} ${text}`)
  if (lines.length > MAX) lines.splice(0, lines.length - MAX)
}

export function clientLogText() {
  return lines.join('\n')
}

export function clearClientLog() {
  lines.length = 0
}

let installed = false

// `target` is window in the app; tests pass a fake with addEventListener and a console.
export function installClientLog(target = globalThis.window, con = globalThis.console) {
  if (installed || !target) return
  installed = true
  target.addEventListener?.('error', (e) => record('error', 'uncaught', e?.message || 'error'))
  target.addEventListener?.('unhandledrejection', (e) => record('error', 'unhandled', e?.reason ?? 'rejection'))
  for (const level of ['warn', 'error']) {
    const orig = con?.[level]
    if (typeof orig !== 'function') continue
    con[level] = (...a) => {
      record(level, ...a)
      orig.apply(con, a)
    }
  }
}
