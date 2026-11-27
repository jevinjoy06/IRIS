import { useEffect, useState } from 'react'
import { useStore } from '../lib/store'
import { NIGHT_CAPTION_MS } from '../lib/orb'
import { Inline } from './Markdown'
import { captionSource } from '../lib/markdown'

const VOICE_CHARS = 50

// One caption line: IRIS's own words once they are audible, otherwise the
// user's last utterance. Fades after a quiet spell, never mid-sentence.
export default function Caption({ size = 'lg', night = false }) {
  const reply = useStore((s) => s.replyText)
  const reveal = useStore((s) => s.replyReveal)
  const error = useStore((s) => s.replyError)
  const utterance = useStore((s) => s.utterance)
  const listening = useStore((s) => s.hubState === 'listening')
  const busy = useStore((s) => s.speaking || s.awaitingAudio || s.sending || s.streaming)

  const showReply = reveal && reply
  const text = showReply ? reply : utterance
  const role = showReply ? 'iris' : 'user'

  const [visible, setVisible] = useState(true)
  useEffect(() => {
    setVisible(true)
    if (busy || !text) return
    const quiet = role === 'iris' ? 12000 : 6000
    // Night: a desk display should not keep talking; the caption hides after 30 s at most.
    const t = setTimeout(() => setVisible(false), night ? Math.min(quiet, NIGHT_CAPTION_MS) : quiet)
    return () => clearTimeout(t)
  }, [text, busy, role, night])

  // The voice pipeline woke up and is waiting for the user: say so, in the caption's own voice.
  if (listening && !busy && !showReply) {
    return (
      <p aria-live="polite" className={`fadein text-center text-tx-3 ${size === 'lg' ? 'text-title' : 'text-lead'}`}>
        Listening…
      </p>
    )
  }
  if (!text) return <div className="h-[2px]" />

  // The big 34 px voice size only fits a short line; longer text steps down to 20 px so it is not cut off (Ambient hands
  // anything past READING_CHARS to the scrolling reading panel instead).
  const big = size === 'lg' && !(role === 'iris' && text.length > VOICE_CHARS)
  return (
    <p
      key={role + (showReply ? '' : utterance)}
      aria-live="polite"
      className={`fadein line-clamp-6 max-w-full text-center text-balance [overflow-wrap:anywhere] transition-opacity duration-700 ${visible ? 'opacity-100' : 'opacity-0'} ${
        role === 'iris'
          ? `${big ? 'text-voice' : 'text-title'} ${error ? 'text-st-fail' : 'text-tx'}`
          : `${big ? 'text-title' : 'text-lead'} text-tx-3`
      }`}
    >
      {role === 'user' ? `“${text}”` : <Inline text={captionSource(text)} links={false} />}
    </p>
  )
}
