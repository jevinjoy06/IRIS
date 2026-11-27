import { useEffect, useRef, useState } from 'react'
import { UNDO_FAILED, UNDO_MS, dismissToast, isPaused, secondsLeft, settleUndo, subscribeToast, tick } from '../lib/undoToast'

// Mounted once in the Command Center. The newest toast replaces the older one. The countdown is text plus a bar whose
// width is set from state (no CSS animation, so nothing to reduce). It stops on hover, on focus and while the window is hidden.
export default function UndoToast() {
  const [toast, setToast] = useState(null)
  const [left, setLeft] = useState(UNDO_MS)
  const [flags, setFlags] = useState({ hover: false, focus: false, hidden: typeof document !== 'undefined' && document.visibilityState === 'hidden' })
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState(null) // {text, error}: the outcome of an Undo that did not simply succeed
  const flagsRef = useRef(flags)
  const leftRef = useRef(left)
  flagsRef.current = flags
  leftRef.current = left

  useEffect(() => subscribeToast((t) => { setToast(t); setLeft(t?.ms ?? UNDO_MS); leftRef.current = t?.ms ?? UNDO_MS; setBusy(false); setNote(null) }), [])
  useEffect(() => {
    const on = () => setFlags((f) => ({ ...f, hidden: document.visibilityState === 'hidden' }))
    document.addEventListener('visibilitychange', on)
    return () => document.removeEventListener('visibilitychange', on)
  }, [])
  useEffect(() => {
    if (!toast) return undefined
    let last = Date.now()
    const t = setInterval(() => {
      const now = Date.now()
      const next = tick(leftRef.current, now - last, isPaused(flagsRef.current))
      last = now
      leftRef.current = next
      setLeft(next)
      if (next <= 0) dismissToast(toast.id)
    }, 200)
    return () => clearInterval(t)
  }, [toast])

  if (!toast) return null
  const undo = async () => {
    setBusy(true)
    let r
    try { r = await toast.onUndo?.() } catch { r = { ok: false, text: UNDO_FAILED } }
    const out = settleUndo(r)
    if (out.dismiss) { dismissToast(toast.id); return }
    // Stay open with the real outcome and give the owner time to read it.
    setBusy(false)
    setNote({ text: out.text, error: out.error })
    setLeft(toast.ms)
    leftRef.current = toast.ms
  }
  const finished = !!note && !note.error
  return (
    <div
      role={note?.error ? 'alert' : 'status'}
      aria-live={note?.error ? 'assertive' : 'polite'}
      data-testid="undo-toast"
      onMouseEnter={() => setFlags((f) => ({ ...f, hover: true }))}
      onMouseLeave={() => setFlags((f) => ({ ...f, hover: false }))}
      onFocus={() => setFlags((f) => ({ ...f, focus: true }))}
      onBlur={() => setFlags((f) => ({ ...f, focus: false }))}
      className="fadein fixed bottom-24 left-1/2 z-50 w-[min(420px,calc(100vw-24px))] -translate-x-1/2 md:left-auto md:right-[calc(440px+1rem)] md:translate-x-0 overflow-hidden rounded-card border border-[var(--line-strong)] bg-ink-2 shadow-[0_16px_40px_-16px_rgba(0,0,0,0.6)] max-md:bottom-28"
    >
      <div className="flex items-center gap-3 px-4 py-3">
        <p className="min-w-0 flex-1 text-body text-tx [overflow-wrap:anywhere]">{note ? note.text : toast.text}</p>
        {toast.onUndo && !finished && <button type="button" disabled={busy} onClick={undo} className="press rounded-full bg-wash/[0.09] px-3.5 py-1.5 text-small text-tx hover:bg-wash/[0.14] disabled:opacity-40 [@media(pointer:coarse)]:min-h-11">Undo</button>}
        <span className="tnum w-5 shrink-0 text-right text-micro text-tx-3" aria-hidden="true">{secondsLeft(left)}</span>
        <button type="button" onClick={() => dismissToast(toast.id)} className="press shrink-0 text-small text-tx-3 hover:text-tx [@media(pointer:coarse)]:min-h-11 [@media(pointer:coarse)]:px-2">Close</button>
      </div>
      <div className="h-0.5 bg-[var(--line)]" aria-hidden="true"><div className="h-full bg-st-idle/60" style={{ width: `${Math.round((left / toast.ms) * 100)}%` }} /></div>
    </div>
  )
}
