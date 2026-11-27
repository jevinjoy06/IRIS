import { useEffect, useState } from 'react'
import { sanitizeText } from '../lib/util'

// R2-07: tells the owner, in words and not only colour, when IRIS has just taken a picture of one window (Ctrl+Shift+L)
// or declined to. It never shows the picture, keeps nothing, and clears itself.
const SHOW_MS = 6000

export function lookMessage(ev) {
  if (!ev || typeof ev !== 'object') return null
  if (ev.state === 'captured') return { tone: 'ok', text: `IRIS looked at "${sanitizeText(String(ev.window || 'a window')).slice(0, 80)}" once. Ask what it means.` }
  if (ev.state === 'refused') return { tone: 'warn', text: String(ev.message || 'That window looks private, so IRIS will not look at it.') }
  if (ev.state === 'error') return { tone: 'warn', text: String(ev.message || 'IRIS could not look at that window.') }
  return null
}

export default function CaptureIndicator() {
  const [msg, setMsg] = useState(null)
  useEffect(() => {
    const off = window.irisLook?.onLook?.((ev) => setMsg(lookMessage(ev)))
    return () => off?.()
  }, [])
  useEffect(() => {
    if (!msg) return
    const t = setTimeout(() => setMsg(null), SHOW_MS)
    return () => clearTimeout(t)
  }, [msg])
  if (!msg) return null
  return (
    <div className="fadein pointer-events-none fixed inset-x-0 bottom-4 z-40 flex justify-center px-4" role="status" aria-live="polite" data-testid="capture-indicator">
      <p className={`rounded-full border bg-ink-1 px-4 py-2 text-small text-tx ${msg.tone === 'ok' ? 'border-st-ok/40' : 'border-st-acting/40'}`}>{msg.text}</p>
    </div>
  )
}
