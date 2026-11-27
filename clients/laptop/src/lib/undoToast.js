// U12: the undo toast (r7 section 5.5). One toast at a time (newest replaces older), 10 s (15 s for a rollback) with a visible countdown that
// stops while the pointer is over it, while it has keyboard focus and while the window is hidden. Pure timer maths
// plus a tiny publish/subscribe so any part of the app can say "show this".

export const UNDO_MS = 10000
/** Undoing a file rollback needs longer than a memory save: 15 s (still paused by hover, focus and a hidden window). */
export const ROLLBACK_UNDO_MS = 15000

/** Advance the remaining time. Paused toasts do not move. */
export const tick = (remaining, dt, paused) => (paused ? remaining : Math.max(0, remaining - Math.max(0, dt)))
export const secondsLeft = (remaining) => Math.ceil(remaining / 1000)
export const isPaused = ({ hover, focus, hidden }) => !!(hover || focus || hidden)

export const UNDO_FAILED = 'Could not undo that. Nothing was changed.'

/**
 * What the toast does after an Undo. `onUndo` may return nothing (done), {ok:false,text} (failed: stay open, say so),
 * or {ok:true,note} (done, but tell the owner something, e.g. files edited since were skipped). Anything odd is a failure.
 */
export function settleUndo(r) {
  if (r === undefined || r === null) return { dismiss: true, text: '', error: false }
  if (typeof r !== 'object' || r instanceof Error || r.ok === false) return { dismiss: false, text: (r && r.text) || UNDO_FAILED, error: true }
  if (r.note) return { dismiss: false, text: String(r.note), error: false }
  return { dismiss: true, text: '', error: false }
}

let current = null
const subs = new Set()
const emit = () => subs.forEach((f) => f(current))
let seq = 0

export const subscribeToast = (f) => { subs.add(f); f(current); return () => subs.delete(f) }
export const dismissToast = (id) => { if (!id || current?.id === id) { current = null; emit() } }
/** `text` is a finished sentence; `onUndo` may be async. */
export function showUndo({ text, onUndo, ms = UNDO_MS }) {
  current = { id: ++seq, text: String(text ?? '').slice(0, 160), onUndo, ms }
  emit()
  return current.id
}

/** Toast copy for a memory_saved activity event. A sensitive or held write shows no content. */
export function memoryToastText(data = {}) {
  if (data.held || data.quarantined) return 'Held for review'
  const p = typeof data.preview === 'string' ? data.preview.trim() : ''
  if (data.sensitive || !p) return 'Saved to memory'
  return `Saved: ${p}`
}
