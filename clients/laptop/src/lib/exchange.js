// "Latest exchange" rules (docs/ui/fullscreen-fix.md). Pure, so node --test can check them.
//
// The owner types in the Command Center and her answer has to appear right there, not only on the Ask screen. The hub
// state already holds everything: `thread` (turns), `sending`/`streaming`, `replyText`, `replyError`. This turns that into
// one small object the inline panel draws, and holds the Ambient rules for long replies.

export const READING_CHARS = 140 // Ambient: longer than this is read, not "spoken" as a big caption
export const PREVIOUS_TURNS = 6 // older turns kept above the latest one, scrollable
export const STICK_SLACK_PX = 48 // within this of the bottom counts as "following the newest text"

/**
 * @param {{ thread?: {id:string, role:string, text:string}[], sending?: boolean, streaming?: boolean, replyText?: string, replyError?: boolean }} s
 * @returns {{ active: boolean, phase: 'none'|'thinking'|'streaming'|'done'|'error', user: string, reply: string, previous: object[] }}
 */
export function latestExchange(s) {
  const thread = Array.isArray(s.thread) ? s.thread : []
  const reply = typeof s.replyText === 'string' ? s.replyText : ''
  let at = -1
  for (let i = thread.length - 1; i >= 0; i--) if (thread[i].role === 'user') { at = i; break }
  const user = at >= 0 ? String(thread[at].text ?? '') : ''
  const previous = at > 0 ? thread.slice(Math.max(0, at - PREVIOUS_TURNS), at) : []
  // A resumed thread alone is history, not an exchange: it needs a turn in flight or a reply on screen.
  const active = Boolean(s.sending || s.streaming || reply)
  let phase = 'none'
  if (active) phase = s.replyError ? 'error' : s.streaming ? 'streaming' : s.sending && !reply ? 'thinking' : s.sending ? 'streaming' : 'done'
  return { active, phase, user, reply, previous }
}

/** Is the scroller within slack of its end (so new text should keep it pinned to the bottom)? */
export function nearBottom(el, slack = STICK_SLACK_PX) {
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= slack
}

/**
 * Ambient: a long reply is shown in a bounded, scrolling reading panel instead of the big caption. Once a turn has gone to
 * the panel it stays there (`sticky`), so the layout does not flip back while the text is still streaming in.
 */
export function ambientReplyMode(text, { sticky = false } = {}) {
  const len = String(text || '').length
  if (len === 0) return 'none'
  return sticky || len > READING_CHARS ? 'reading' : 'caption'
}

/** Orb diameter in Ambient: reading a long reply uses a small orb (and a smaller one when expanded) so text gets the room. */
export function ambientOrbSize(fit, { reading = false, expanded = false } = {}) {
  if (!reading) return fit
  return Math.min(fit, expanded ? 48 : 72)
}
